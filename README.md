# SolverScout Agent — University Demo

**2.3.0 Beta 3** · Python package `2.3.0b3`

[Download the preview ZIP](https://github.com/payamshoartajahmadi-lab/SolverScout/releases/download/v2.3.0-beta.3/SolverScout-2.3.0-beta.3.zip) · [Release notes and checksum](https://github.com/payamshoartajahmadi-lab/SolverScout/releases/tag/v2.3.0-beta.3)

Extract the complete archive. Open `START_HERE_FA.html` for six saved reports, or run `python3.12 preview.py` (on Windows, use `py -3.12 preview.py`) in the folder containing the launcher. The first run installs dependencies. The preview uses a separate data folder and opens the UI on port 18571. Append `stop` to stop it.

The assistant lets you review a draft, start a run, follow progress and ask about recorded results or errors. Manual runs remain available. Each chat message is a separate request to the configured model and can incur charges. Chat stays in the current session.

Stop the previous version and back up your data before upgrading. To preserve Beta 2’s behavior the launcher reuses `~/SolverScout-2.3.0-beta.1-Data` first, then `~/SolverScout-2.3.0-beta.2-Data`. New installations use `~/SolverScout-2.3.0-beta.3-Data`. Pass `--data-dir DIR` on every command to select another location.

Beta 3 can compare two qualified configurations in one request. Each pilot has its own budget and recorded outcome. If you revise a formulation, the agent must use evidence from the active revision. You can ask about the winning method and the verified result after a run. Changing methods during a solve based on progress remains disabled. [Release notes](RELEASE_NOTES.md) · [A4 acceptance](docs/product/A4_LIVE_ACCEPTANCE_FA.md) · [C2 follow-up](docs/product/A4_C2_FOLLOWUP_FA.md)

SolverScout takes an optimization problem as text, a formula, and, when needed, a data file. One language model uses tool calling through a configured API to choose the next step. Whether to research, compare methods, or run pilots depends on the problem. The report records the method actually used, the computed result, and whether an independent check verified the answer.

Agent tools include `list_capabilities`, `search_sources`, `read_data`, `run_solver`, `run_python`, and `verify_solution`. The interface and numerical work run on your computer. Select `local_process` to run Python without Docker in a separate process with your account's permissions. Configure the provider, tool-calling model, and API key in the interface. Available tools and libraries define which problems can be modeled, solved, and checked. An extensible tool set offers no guarantee that every problem can be solved or that every solution is globally optimal.

[راهنمای فارسی](README_FA.md) · [P3 Fix offline installation](docs/product/P3_FIX_INSTALL_FA.md) · [P3 demo](docs/product/P3_INSTALL_DEMO_FA.md) · [Local Python](docs/agent/LOCAL_PROCESS_FA.md)

## Run from a source checkout

Install Python 3.12. Run the scripts from the repository root. The setup script includes a local numerical smoke test. Run setup once for a fresh installation. The installation folder holds the program, and the per-user data folder holds settings, sources, and run history.

On macOS:

```sh
./scripts/setup.sh
./scripts/start.sh
```

On Windows, from PowerShell:

```powershell
.\scripts\setup.bat
.\scripts\start.bat
```

Open the address printed by start. In the model connection settings, enter your provider, tool-calling model, and API key. Open **Manual run** («اجرای دستی»). Under **Tools and sources readiness** («آمادگی ابزارها و منابع»), select **Local Python process** («پردازهٔ محلی Python») and save the runtime. Enter a small optimization problem or attach a CSV and describe the goal and constraints. The run report is available to read and download once the run finishes. The starter commands, a sample problem, and data directory details are in the [quick start](QUICKSTART_FA.md).

The three recorded live agent demo scenarios ran on macOS arm64. The Windows commands describe installation for this preview. The Windows acceptance results below apply to the earlier delivery.

## Legacy workflow and release history

### First university Windows delivery

**SolverScout — First University Windows Delivery** is a pre-release tagged `v2.1.0-rc.3`; the application version remains `2.1.0rc3`. Clean Windows installation, service health, UI, stop and restart passed with a separate environment and data directory. Run **only one instance at a time**, including when ports or data directories differ. Clean Mac installation and its complete acceptance path (AC14) remain unaccepted; the overall acceptance matrix remains `NOT_READY`.

Version 2.1.0rc3 prepares six installed MEALPY implementations — ABC, PSO, CMA-ES, DE, GWO and WOA — for bounded, deterministic, single-objective continuous problems with 2–30 real variables and no general constraints. Environment-specific qualification precedes use. The API model proposes three candidates from the qualified catalog; measured pilot runs determine the winner. Reports preserve numerical verification, evidence, evaluation budgets, seeds, implementation versions and the origin of analytical text.

Use the [Windows installation guide](docs/WINDOWS_RC3_INSTALL_FA.md), [university preparation guide](DELIVERY_GUIDE_FA.md) and [release notes](docs/delivery/windows-rc3/RELEASE_BODY_FA.md). The release retains the tested ZIP with manifest commit `32e222e21550f0b881c7e54f180043c7589c13bc`; its tag also includes delivery records and merge history with the same executable code.

Recorded rc3 verification is 1,023 offline tests passed and one deselected. U1 report regeneration passed using stored computations; it is not a new complete solve. Historical Windows rc2 results remain U2 passed, U1 numerically valid with a mixed report, and `NOT_READY` after 17 model submissions. The separate 965-pass offline rc2 baseline and unrun live rc2 Mac acceptance remain unchanged; see [verification results](TEST_RESULTS_V21.md).

### Earlier development plan

The [version 2 development specification](docs/P_MC_Web_Research_Optimization_Development_Spec_v2.0.md) describes live research in user-selected web sources, evidence-backed suggestions, and an extensible catalog of qualified solver implementations. **The development preview on `dev` implements the versioned catalog and the bounded Tavily workflow. See the [v2 setup and migration guide](docs/UPGRADE_V2_FA.md) and [verification results](TEST_RESULTS_V2.md) for the tested scope.**

## Verification and documentation

- [Quick start](QUICKSTART_FA.md)
- [Recorded test results and limitations](TEST_RESULTS.md)
- [Implementation status](IMPLEMENTATION_STATUS.md)
- [Release notes](RELEASE_NOTES.md)

SolverScout was previously named P_MC. No API keys or user run databases are included in this repository.
