# Eevee

**Eevee is a multi-agent research harness that orchestrates Claude Code and Codex for open-ended experimentation.**

Start with a codebase and a research question. From a single CLI session, you can direct a team of agents that propose competing hypotheses, run experiments in separate workspaces, and use the results to choose what to test next.

Eevee keeps a persistent record of the search, including negative results and untested alternatives. You can revisit an earlier branch, challenge an assumption, or leave the team to explore autonomously. Use either CLI on its own or combine both in one study.

**English** · [日本語](README.ja.md)  |  [Quickstart](#quickstart) · [Research workflow](#research-workflow) · [Hybrid execution](#hybrid-execution) · [Docs](docs/README.md) · [MIT License](LICENSE)

## Research workflow

![The Interface passes your goals to the Coordinator and relays questions back to you. The Coordinator assigns work to Executors and uses their findings to choose the next experiment.](docs/images/agent-workflow.svg)

| Role | Responsibility |
| --- | --- |
| **Interface** | Runs in your terminal. Relays your objectives, feedback, and approvals to the research process. |
| **Coordinator** | Formulates competing hypotheses, prioritizes experiments, and reviews the evidence for and against each hypothesis. |
| **Executor** | Investigates a question, implements and tests a candidate, or independently reviews a strategy. Reports findings, limitations, and proposed follow-up work. |

The Coordinator prioritizes hypotheses by expected improvement, confidence, and how much a positive or negative result would change the search strategy. Executors share plans before implementation to flag redundant work while preserving deliberate replications.

- **Solution map.** The research wiki organizes approaches by field, assumptions, and open questions. It includes directions that have yet to be tested.
- **Hypothesis tree.** Each branch connects a hypothesis to its experiments, code changes, and results. Findings from child branches inform subsequent decisions, including after a study resumes.
- **Independent evaluation.** When you supply an evaluation command, Eevee runs it on a saved copy of the candidate. It supports scalar objectives, multiple metrics, and pass/fail checks. For qualitative studies, the Coordinator can review reports and artifacts directly.

## Quickstart

Eevee is in active development. macOS is the primary test platform.

Install [uv](https://docs.astral.sh/uv/) and sign in to [Claude Code](https://github.com/anthropics/claude-code) or the [Codex CLI](https://github.com/openai/codex). Eevee requires Python 3.11 or later. Either CLI alone supports the full development loop, including independent evaluation.

```bash
git clone https://github.com/hirune924/eevee.git
cd eevee
```

Run one of the following commands from the Eevee checkout. Replace `../my-project` with the directory you want the agents to work on.

| Primary agent | Launch |
| --- | --- |
| Claude Code | `uv run --extra claude eevee --provider claude --cwd ../my-project` |
| Codex | `uv run eevee --cwd ../my-project` |

With Codex installed, `uv run eevee` opens Codex in the current directory. To pass native CLI options, put them after `--`. If Codex requests hook approval, review the `eevee.run_bridge hook codex` session hook.

> [!IMPORTANT]
> By default, development evaluation runs commands and candidate code in a fresh copy with the local service's filesystem and network access. Use this mode only for trusted projects. For offline evaluation with writes restricted to the copy, add `--evaluation-runner codex-sandbox` (requires Codex CLI). Final evaluation on a held-out dataset still requires macOS and Codex CLI.
>
> Eevee snapshots the project when a study starts. The snapshot can include untracked files, even those listed in `.gitignore`. Keep credentials and held-out answers outside the research directory. Exclude `.eevee/` from version control.

### Start and steer a study

Describe your research objective in the CLI and ask Eevee to start a study. Specify any evaluation criteria, protected inputs, or stopping conditions that matter. You can switch modes in the same conversation at any point.

| Mode | Behavior |
| --- | --- |
| **Plan** (default) | Investigates the problem and proposes alternatives. Waits for your approval before starting new experiments. |
| **Interactive** | Consults you at major decisions or at an interval you specify. Continues with its recommendation unless you ask it to wait. |
| **Auto** | Selects and runs experiments autonomously. Required permissions and decisions that only you can make still reach the Interface. |

**Studies have no default trial limit.** Closing the CLI leaves the local research service running. Ask the Interface to pause the study to interrupt active work. To return, launch Eevee in the same project with the same primary agent, reopen the original conversation with `/resume`, and ask to resume the study.

### Inspect a study

In another terminal, run the viewer from the Eevee checkout with the same project path.

```bash
uv run eevee view --cwd ../my-project
```

The local, read-only viewer lets you navigate the research wiki and hypothesis tree, inspect diffs and execution logs, and review token usage by agent. Use the CLI to steer the study and handle approvals.

### Language

English is the default for new studies and the viewer. Add `--lang ja` to the launch command for Japanese conversation and research records. The language is saved with the study. Studies created before language selection retain Japanese.

The viewer has its own `--lang en` or `--lang ja` option. Changing the display language preserves the original text of reports, evidence, and logs.

## Hybrid execution

Keep the Interface and Coordinator on the primary agent and assign a share of Executor tasks to the other provider. Sign in to both CLIs first.

```bash
uv run --extra claude eevee --provider claude --secondary codex --cwd ../my-project
```

- `--secondary-ratio` sets the target fraction of Executor assignments for the secondary provider (default `0.2`). Set it to `0` to reserve the secondary provider for strategy reviews.
- `--model` and `--secondary-model` select the respective models. By default, each CLI uses its configured model.

The Coordinator can request an independent assessment when progress stalls or several approaches rely on the same assumption. Both providers may process project code and research records in a hybrid study.

## Documentation and development

The [documentation index](docs/README.md) links to the [user guide](docs/usage.md), [research design](docs/research.md), [architecture](docs/architecture.md), and [roadmap](docs/roadmap.md). The detailed guides are in Japanese.

Report bugs and propose improvements in [Issues](https://github.com/hirune924/eevee/issues). Include the CLI, mode, and steps to reproduce the issue. Remove sensitive information before sharing logs from `.eevee/service/`.

Run the test suite from the repository root.

```bash
uv run --locked python -m unittest discover -s tests
```

## License

[MIT](LICENSE) © 2026 hirune924
