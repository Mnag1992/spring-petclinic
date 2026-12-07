#!/usr/bin/env python3
"""Compare the agent's own impact analysis with graphify's call/import graph over past changes.

Run it at the root of a repo that already has post_merge_qa_agent.py and qa-agent/qa-agent.config.json:

    pip install graphifyy
    python qa-agent/graphify_compare.py --commits 6 --out graphify-compare.md

For each of the last N commits that touch application code it checks out that commit in a temporary worktree,
builds a graphify code graph there (`graphify extract . --code-only`, local, no LLM), then asks both analyses the
same question: "which code is affected, and so which existing tests would be picked?".

Nothing here changes the agent. It only measures. Context sizes are character counts (an estimate, not tokens).
"""
import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
AGENT = "post_merge_qa_agent.py"


def sh(cmd, cwd=None, env=None, check=True):
    r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed: {(r.stderr or r.stdout)[-600:]}")
    return r


# --------------------------------------------------------------------------- #
# One commit, run INSIDE the worktree: both analyses, JSON on stdout
# --------------------------------------------------------------------------- #
def analyse_one(base, head, graph_path, depth):
    sys.path.insert(0, os.getcwd())
    os.environ["DIFF_BASE"], os.environ["DIFF_HEAD"] = base, head
    spec = importlib.util.spec_from_file_location("agent", os.path.join(os.getcwd(), AGENT))
    m = importlib.util.module_from_spec(spec)
    sys.argv = ["agent"]
    spec.loader.exec_module(m)

    diff, files = m.get_post_merge_diff()
    projects = m.load_projects()
    static = m.static_impact(files, projects)
    inventory = m.load_e2e_inventory()

    def journey(names):
        """Existing journeys (specs) for a set of impacted projects: what the pipeline would run."""
        if static["full_run"]:
            names = list(projects)
        out = {m.spec_file(s) for n in names for s in m.specs_for(n)}
        out |= {f for f in m.list_spec_files(m.GENERATED_DIR) if m.generated_owner(f) in set(names)}
        return {s for s in out if os.path.exists(s)}

    changed_app = sorted({f for fs in static["changed_src_files"].values() for f in fs})
    ours_projects = set(static["changed_projects"]) | set(static["indirectly_impacted_projects"])
    ours_files = set(changed_app) | set(static["dependent_files"])

    from graphify.affected import affected_nodes, load_graph
    g = load_graph(Path(graph_path))
    by_file = {}
    for nid, data in g.nodes(data=True):
        sf = str(data.get("source_file") or "").replace("\\", "/").lstrip("./")
        if sf:
            by_file.setdefault(sf, []).append(str(nid))

    def is_test_or_support(f):
        return f.startswith(m.E2E_DIR.rstrip("/") + "/") or any(
            f.startswith(d.rstrip("/") + "/") for d in m.CFG["support_dirs"])

    g_files, unseen = set(changed_app), []
    for f in changed_app:
        seeds = by_file.get(f.lstrip("./"), [])
        if not seeds:
            unseen.append(f)  # graphify has no node for this file (e.g. a template it does not parse)
            continue
        for seed in seeds[:80]:
            for hit in affected_nodes(g, seed, depth=depth):
                sf = str(g.nodes[hit.node_id].get("source_file") or "").replace("\\", "/").lstrip("./")
                for cand in (sf, str(hit.via_file or "").replace("\\", "/").lstrip("./")):
                    if cand and os.path.exists(cand) and not is_test_or_support(cand):
                        g_files.add(cand)
    g_projects = set(static["changed_projects"])
    for f in g_files:
        g_projects |= set(m.owners_of(f, projects))

    def size(st, trim=False):
        """Characters in Agent 1's prompt. trim=True leaves out the source of tests that are not candidates for this
        change (today every test file is pasted into the prompt, whatever the change touches)."""
        n = len(m.build_agent1_prompt(diff, st, inventory))
        if trim:
            for f in {t["file"] for t in inventory} - set(st["candidate_specs"]):
                n -= len(f"### {f}\n```{m.CODE_LANG}\n{m.read(f, 5000)}\n```") + 2
        return n

    ours_specs, g_specs = journey(ours_projects), journey(g_projects)
    static_g = dict(static, dependent_files=sorted(g_files - set(changed_app)),
                    indirectly_impacted_projects=sorted(g_projects - set(static["changed_projects"])),
                    candidate_specs=sorted(g_specs))
    return {
        "files": files, "changed_app": changed_app, "full_run": static["full_run"],
        "ours": {"files": sorted(ours_files), "projects": sorted(ours_projects), "specs": sorted(ours_specs)},
        "graphify": {"files": sorted(g_files), "projects": sorted(g_projects), "specs": sorted(g_specs)},
        "graphify_unseen_files": unseen,
        "graph": {"nodes": g.number_of_nodes(), "edges": g.number_of_edges()},
        "context_chars": {"current": size(static), "ours_trimmed": size(static, trim=True),
                          "graphify_trimmed": size(static_g, trim=True)},
    }


# --------------------------------------------------------------------------- #
# Driver: commits -> worktrees -> graph -> analyse_one -> markdown
# --------------------------------------------------------------------------- #
def pick_commits(n, src_dir):
    out = sh(["git", "log", "--no-merges", "--format=%H", "-n", str(n * 6), "--", src_dir]).stdout.split()
    picked = []
    for sha in out:
        parents = sh(["git", "rev-list", "--parents", "-n", "1", sha]).stdout.split()[1:]
        if parents:
            picked.append((parents[0], sha))
        if len(picked) >= n:
            break
    return picked


def short(p):
    return os.path.basename(p)


def render(rows, depth):
    L = ["# graphify vs. the agent's own impact analysis", "",
         f"Commits compared: {len(rows)}. graphify depth: {depth} (callers of callers). "
         "Context sizes are character counts (estimate), for the Agent 1 prompt only: "
         "A = prompt as it is today; B = same, leaving out the source of tests that are not candidates (no graphify); "
         "C = the same trimming, using graphify's candidates.", "",
         "| Commit | Changed app files | Dependents: ours / graphify | Specs picked: ours / graphify | Verdict | Prompt chars A / B / C |",
         "|---|---|---|---|---|---|"]
    same = missed = extra = both = 0
    details = []
    for r in rows:
        if "error" in r:
            L.append(f"| `{r['sha'][:7]}` | - | - | - | ⚠️ {r['error'][:80]} | - |")
            continue
        o, g = set(r["ours"]["specs"]), set(r["graphify"]["specs"])
        miss, add = sorted(o - g), sorted(g - o)
        verdict = "✅ same" if not miss and not add else ("❌ graphify would skip " + str(len(miss)) if miss and not add
                                                         else ("➕ graphify adds " + str(len(add)) if add and not miss else "↔ differ"))
        same += not miss and not add
        missed += bool(miss)
        extra += bool(add)
        both += bool(miss and add)
        dep_o = len(set(r["ours"]["files"]) - set(r["changed_app"]))
        dep_g = len(set(r["graphify"]["files"]) - set(r["changed_app"]))
        L.append(f"| `{r['sha'][:7]}` | {len(r['changed_app'])} | {dep_o} / {dep_g} | {len(o)} / {len(g)} | {verdict} | "
                 f"{r['context_chars']['current']:,} / {r['context_chars']['ours_trimmed']:,} / {r['context_chars']['graphify_trimmed']:,} |")
        if miss or add or r["graphify_unseen_files"]:
            details.append(f"**`{r['sha'][:7]}`** " + "; ".join(filter(None, [
                f"only ours: {', '.join(map(short, miss))}" if miss else "",
                f"only graphify: {', '.join(map(short, add))}" if add else "",
                f"files graphify has no node for: {', '.join(map(short, r['graphify_unseen_files']))}"
                if r["graphify_unseen_files"] else ""])))
    ok = [r for r in rows if "error" not in r]
    L += ["", "## Summary", "",
          f"- Same specs picked: {same} of {len(ok)}",
          f"- graphify would have skipped a spec we run: {missed}",
          f"- graphify would have added a spec we skip: {extra}"]
    if ok:
        avg = lambda k: sum(r["context_chars"][k] for r in ok) / len(ok)
        A, B, C = avg("current"), avg("ours_trimmed"), avg("graphify_trimmed")
        L.append(f"- Average Agent 1 prompt (estimate): A {A:,.0f} chars; B {B:,.0f} ({(B - A) / A * 100:+.1f}% vs A, no graphify "
                 f"needed); C {C:,.0f} ({(C - B) / B * 100:+.1f}% vs B, what graphify adds on top of trimming)")
        L.append(f"- Graph size at the latest commit: {ok[0]['graph']['nodes']} nodes, {ok[0]['graph']['edges']} edges")
    if details:
        L += ["", "## Differences to review by hand", ""] + [f"- {d}" for d in details]
    L += ["", "A spec that only one side picks is not automatically wrong. Open the changed code and decide which side was right;",
          "'graphify would skip' is the one that matters, because a skipped spec is a regression that could go unseen."]
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--commits", type=int, default=6)
    ap.add_argument("--depth", type=int, default=2)
    ap.add_argument("--out", default="graphify-compare.md")
    ap.add_argument("--one", nargs=3, metavar=("BASE", "HEAD", "GRAPH"), help="internal: analyse one commit in the cwd")
    a = ap.parse_args()
    if a.one:
        print("@@JSON@@" + json.dumps(analyse_one(*a.one, a.depth)))
        return

    cfg = json.load(open("qa-agent/qa-agent.config.json", encoding="utf-8"))
    src_dir = cfg.get("src_dir", "src")
    commits = pick_commits(a.commits, src_dir)
    if not commits:
        sys.exit(f"No commits touching {src_dir}/ with a parent were found (is the clone shallow? use fetch-depth: 0).")
    root = Path(tempfile.mkdtemp(prefix="gfy-"))
    rows = []
    for base, head in commits:
        wt = root / head[:8]
        row = {"sha": head}
        try:
            sh(["git", "worktree", "add", "--detach", str(wt), head])
            for item in ("qa-agent", AGENT):  # the agent and its config, from the current checkout
                src = Path(item)
                (shutil.copytree(src, wt / item, dirs_exist_ok=True) if src.is_dir() else shutil.copy(src, wt / item))
            env = dict(os.environ, GRAPHIFY_BACKEND="none")
            sh(["graphify", "extract", ".", "--code-only"], cwd=wt, env=env)
            graph = next(iter(sorted(wt.glob("graphify-out/graph.json"))), None) or next(iter(wt.rglob("graph.json")), None)
            if not graph:
                raise RuntimeError("graphify wrote no graph.json")
            r = sh([sys.executable, str(HERE / Path(__file__).name), "--one", base, head, str(graph),
                    "--depth", str(a.depth)], cwd=wt, env=env)
            row.update(json.loads(r.stdout.split("@@JSON@@", 1)[1]))
        except Exception as e:  # one bad commit must not hide the rest
            row["error"] = str(e).replace("\n", " ")
        rows.append(row)
        sh(["git", "worktree", "remove", "--force", str(wt)], check=False)
    Path(a.out).write_text(render(rows, a.depth), encoding="utf-8")
    json.dump(rows, open(a.out.rsplit(".", 1)[0] + ".json", "w"), indent=1)
    print(f"Wrote {a.out}")


if __name__ == "__main__":
    main()
