# Eevee

**Eevee is a multi-agent research harness that orchestrates Claude Code and Codex for open-ended experimentation.**

Start with a codebase and a research question. From a single CLI session, you can direct a team of agents that propose competing hypotheses, run experiments in separate workspaces, and use the results to choose what to test next.

Eevee keeps a persistent record of the search, including negative results and untested alternatives. You can revisit an earlier branch, challenge an assumption, or leave the team to explore autonomously. Use either CLI on its own or combine both in one study.

**English** · [日本語](README.ja.md)  |  [Quickstart](#quickstart) · [Research workflow](#research-workflow) · [Hybrid execution](#hybrid-execution) · [Compute slots](#compute-slots) · [Docs](docs/README.md) · [MIT License](LICENSE)

## Research workflow

![The Interface passes your goals to the Coordinator and relays questions back to you. The Coordinator assigns work to Executors and uses their findings to choose the next experiment.](docs/images/agent-workflow.svg)

| Role | Responsibility |
| --- | --- |
| **Interface** | Runs in your terminal. Relays your objectives, feedback, and approvals to the research process. |
| **Coordinator** | Formulates competing hypotheses, prioritizes experiments, and reviews the evidence for and against each hypothesis. |
| **Executor** | Investigates a question, implements and tests a candidate, or independently reviews a strategy. Reports findings, limitations, and proposed follow-up work. |

The Coordinator prioritizes hypotheses by expected improvement, confidence, and how much a positive or negative result would change the search strategy. Executors share plans before implementation to flag redundant work while preserving deliberate replications.

As the study grows, the Coordinator receives changes to hypotheses, plans, and instructions. Executors see new and revised plans alongside references to unchanged ones. Both roles can retrieve the original evidence and its history. For a fresh perspective, the Coordinator can ask an Executor to propose its own approach before showing it the team's recommendations.

- **Solution map.** The research wiki organizes approaches by field, assumptions, and open questions. It includes directions that have yet to be tested.
- **Hypothesis tree.** Each branch connects a hypothesis to its experiments, code changes, and results. Findings from child branches inform subsequent decisions, including after a study resumes.
- **Independent evaluation.** When an Executor submits a candidate, Eevee runs your evaluation command on a saved copy. It supports scalar objectives, multiple metrics, and pass/fail checks. Investigation reports skip scoring. In both cases, the Coordinator receives the findings, limitations, and proposed next experiments.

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

By default, a change in direction goes to the Coordinator and all current and future Executors. You can also ask the Interface to limit it to the Coordinator, to selected trials, or to Executors that have yet to start. The Coordinator always receives the update. Ask the Interface which active Executors acknowledged it. Acknowledgment confirms receipt only.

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

Sign in to both CLIs. The primary provider runs the Interface and Coordinator. The secondary provider takes a share of Executor assignments and can give an independent assessment when progress stalls. Both providers may process project code and research records.

**Codex as primary, Claude Code as secondary.** Run this from your research project. Replace `../eevee` with the path to the Eevee checkout. `--project` selects Eevee's Python environment and `--cwd "$PWD"` keeps the study in the current directory.

```bash
uv run --project ../eevee --extra claude eevee --cwd "$PWD" \
  --provider codex --secondary claude \
  --secondary-permission-mode auto --compute-slots 1
```

**Claude Code as primary, Codex as secondary.** Run this from the same directory.

```bash
uv run --project ../eevee --extra claude eevee --cwd "$PWD" \
  --provider claude --secondary codex --compute-slots 1
```

- `--secondary-ratio` sets the target fraction of Executor assignments for the secondary provider (default `0.2`). Set it to `0` to reserve the secondary provider for strategy reviews.
- `--model` and `--secondary-model` select the respective models. By default, each CLI uses its configured model.

### Claude Code approvals

With `--secondary claude`, Eevee follows the Codex reviewer by default. Codex auto-review selects Claude's own `auto` mode. Manual review selects `default`. A read-only Codex session takes precedence and selects Claude's `plan` mode.

| Option | How Claude Code handles tool requests |
| --- | --- |
| `--secondary-permission-mode auto` | Claude reviews actions with its own classifier, subject to model and organization support. |
| `--secondary-permission-mode default` | Claude applies its standard permission rules and asks when approval is required. |
| `--secondary-permission-mode acceptEdits` | Claude accepts file edits within the workspace. Other operations may still require approval. |

These settings are independent of the study's **Plan**, **Interactive**, and **Auto** modes. If a confirmation dialog closes without an answer or fails to appear, the request stays pending. Ask the Interface to show it again.

## Compute slots

Use `--compute-slots 1` on a shared CPU or GPU to run one compute-intensive experiment or development evaluation at a time. Use `--compute-slots 2` to allow two at once. The limit applies within one study, with either provider or both. A new study has no concurrency cap unless you specify one.

The Coordinator can start research and editing in parallel. Executors request a slot before moving from light work to heavy computation. Ask the Interface which trials hold a slot and which are waiting. Slots do not pin GPU devices, cap threads, or coordinate separate studies.

### Apply settings to an existing study

1. Ask the Interface to pause the study. If Eevee reports an older service after an update, pause all studies in that project. From the project directory, use `lsof -nP .eevee/service/service.lock` to identify the process. Stop only the verified `eevee.run_service` process. Eevee starts the updated service on launch.
2. Relaunch with the same project and primary provider. Include `--extra claude` for hybrid studies. To change Claude's permission mode, include both `--secondary claude` and `--secondary-permission-mode` with the desired value.
3. Use `/resume` to reopen the original conversation, then ask the Interface to resume the study. The study keeps its saved slot count and permission override unless you supply new values.

## Documentation and development

The [documentation index](docs/README.md) links to the [user guide](docs/usage.md), [research design](docs/research.md), [architecture](docs/architecture.md), and [roadmap](docs/roadmap.md). The detailed guides are in Japanese.

Report bugs and propose improvements in [Issues](https://github.com/hirune924/eevee/issues). Include the CLI, mode, and steps to reproduce the issue. Remove sensitive information before sharing logs from `.eevee/service/`.

Run the test suite from the repository root.

```bash
uv run --locked python -m unittest discover -s tests
```

## License

[MIT](LICENSE) © 2026 hirune924
