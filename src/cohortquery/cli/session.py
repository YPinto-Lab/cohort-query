"""The interactive session: `$ cohortquery`.

Line-oriented on purpose. A full-screen TUI owns the terminal and needs a layout
engine; this needs to show a table, arrow between options, confirm, and repeat.
Every screen here maps to exactly one call the public API already has.

Not unit-tested: verified by running it. The parts worth testing (plan folders, job
templating/status, on_step, GPU wrapping) are extracted into rundir.py/jobs.py/
build.py/adapters.py, which do have tests.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import threading
import time
from datetime import datetime
import shlex
import shutil
import sys
from pathlib import Path

import questionary
from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
from prompt_toolkit.keys import Keys
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.table import Table

import cohortquery
from cohortquery import runtime
from cohortquery.bioproject_rollup import BioProjectRollup, ProjectRow
from cohortquery.cli import jobs, progress, rundir, watch
from cohortquery.cli.render import (bioproject_choice_label, bioproject_columns,
                               bioproject_tsv, parse_selection, narrow_warning, overlap_rows,
                               preview_line)
from cohortquery.plan import Plan, load_plan
from cohortquery.settings_file import CONFIG_PATH, stored_settings, write_settings
from cohortquery.sources import ProfilerFamily, Source, SourceKind

console = Console()
logger = logging.getLogger("cohortquery.session")

_PICKER_STYLE = questionary.Style([
    # noinherit + explicit fg/bg:default clears whatever fill/weight the terminal
    # theme would otherwise paint behind a styled token -- the dot indicator is
    # the only marker of a checked row, no bold, no background block.
    ("selected", "noinherit fg:default bg:default"),
    ("pointer", "noinherit fg:default bg:default"),
    ("highlighted", "noinherit fg:default bg:default"),
])


def main() -> None:
    """`cohortquery` starts a session; `cohortquery load` picks a saved plan from a list;
    `cohortquery load plans/x[/plan.json]` reattaches to one directly."""
    if len(sys.argv) > 1 and sys.argv[1] == "load":
        path = _pick_plan() if len(sys.argv) == 2 else _plan_json(Path(sys.argv[2]))
        if path is not None:
            _load(path)
        return
    console.clear()
    _configure()
    _session()


def _plan_json(path: Path) -> Path:
    """`cohortquery load plans/x` and `cohortquery load plans/x/plan.json` both work."""
    return path / "plan.json" if path.is_dir() else path


def _pick_plan(root: Path = rundir.PLANS_ROOT) -> Path | None:
    """List saved plans newest first, named by question + interpretation."""
    plan_paths = sorted(root.glob("*/plan.json"), reverse=True)
    if not plan_paths:
        console.print(f"[yellow]no saved plans under {root}[/yellow]")
        return None
    choices = [questionary.Choice(title=_plan_label(path), value=path) for path in plan_paths]
    return questionary.select("Which plan?", choices=choices).ask()


def _plan_label(path: Path) -> str:
    payload = json.loads(path.read_text())
    ts = path.parent.name[:15]                        # YYYYMMDD_HHMMSS, slug may follow
    when = datetime.strptime(ts, "%Y%m%d_%H%M%S").strftime("%b %d, %Y %H:%M")
    return f"{when}  {payload['question']!r} -- {payload['interpretation']}"


def _configure() -> None:
    """Ask until it works. A mistyped path must produce a sentence and another prompt,
    never a traceback -- HLD C.0.1 makes this the one place the app catches its own
    fail-fast validation instead of letting it reach the user.

    Nothing is written until config() accepts, so a typo or a Ctrl-C cannot leave a
    broken file behind that poisons every later run.
    """
    settings = stored_settings()
    prompted = False
    while True:
        missing = [name for name in ("db", "llm_key") if not settings.get(name)]
        if missing:
            settings.update(_ask_for(missing))
            prompted = True
        try:
            cohortquery.config(db=settings["db"], llm="gemini", llm_key=settings["llm_key"])
        except ValueError as error:
            console.print(f"[red]{error}[/red]")
            settings.pop(_culprit(error), None)
            prompted = True
            continue
        if prompted:
            write_settings(CONFIG_PATH, **settings)
            console.print(f"[green]saved to {CONFIG_PATH}[/green]")
        return


def _culprit(error: ValueError) -> str:
    """Which answer to ask for again. Re-asking for a path the user already got right
    because their key was wrong is the sort of thing that makes people stop using a tool."""
    return "db" if "database file" in str(error) else "llm_key"


def _ask_for(missing: list[str]) -> dict:
    """Only what is actually missing.

    A site that pins the database path -- a launcher on the lab server, say -- should
    leave the user answering one question, not two. Re-asking for a path the machine
    already knows is how a "two questions, once" flow becomes two questions, always.
    """
    ask = {"db": _ask_db, "llm_key": _ask_key}
    answers = {}
    for name in missing:
        value = ask[name]()
        if value is None:              # Ctrl-C or EOF: leave no config behind
            raise SystemExit(0)
        answers[name] = value.strip()  # a tab-completed path arrives with a trailing space
    return answers


def _ask_db() -> str:
    return questionary.path("Path to the SRA x Metalog database").ask()


def _ask_key() -> str:
    return questionary.password("Gemini API key").ask()


def _session() -> None:
    """Loading the local embedder off disk takes ~18s (SapBERT-from-PubMedBERT-fulltext,
    see Docs/plan-warm-embedder-on-startup.md) and would otherwise block the first
    translate() call right after the user hits enter. Starting it on a background
    thread the instant the loop starts overlaps that load with the time spent typing
    the first question instead."""
    threading.Thread(target=runtime.embedder, daemon=True).start()
    question = ""
    plan = None
    plan_dir = None
    while True:
        if plan is None:
            question = questionary.text("What cohort do you need?", default=question).ask()
            if not question:
                return
            plan_dir = rundir.new_plan_dir(question)
            handler = rundir.attach_log_handler(plan_dir)
            logger.info("question -> %r", question)
            plan = _ask(question, plan_dir)
            rundir.detach_log_handler(handler)
            if plan is None:
                continue
        choice = questionary.select("What now?", choices=[
            "Continue", "Refine the question", "Ask new question", "Discard", "Quit"]).ask()
        if choice == "Continue":
            if _continue(plan, plan_dir):
                if not _post_run():
                    return
                plan = None
                question = ""
            # else: cancelled mid-chain -- stay on this same "What now?" menu
        elif choice == "Refine the question":
            plan = None
        elif choice == "Ask new question":
            plan = None
            question = ""
        elif choice == "Discard":
            _discard(plan_dir)
            plan = None
            question = ""
        else:
            return


def _ask(question: str, plan_dir: Path) -> Plan | None:
    """A question the model cannot translate is a screen, not a stack trace."""
    start = time.monotonic()
    with Progress(SpinnerColumn(), TextColumn("thinking"), TimeElapsedColumn(),
                  console=console, transient=True) as progress:
        progress.add_task("")
        plan = cohortquery.ask(question)
    console.print(f"[dim]took {time.monotonic() - start:.1f}s[/dim]")
    if plan.error is not None:
        console.print(f"[red]Could not translate that into a query.[/red]\n{plan.error}")
        return None
    plan.save(plan_dir / "plan.json")
    console.print(f"[bold]{plan.translation.interpretation}[/bold]")
    console.print(preview_line(plan.preview))
    warning = narrow_warning(plan.preview)
    if warning:
        console.print(f"[yellow]{warning}[/yellow]")
    _show_overlap(plan)
    _write_bioproject_table(plan, plan_dir)
    return plan


def _write_bioproject_table(plan: Plan, plan_dir: Path) -> None:
    """The full table goes to a file, not the terminal: dozens of wide rows were
    truncated and scrolled away before the picker. The file is also what the
    researcher hands to their own AI agent to help choose."""
    rows = _bioproject_rows(plan)
    if not rows:
        return
    path = plan_dir / "projects.tsv"
    path.write_text(bioproject_tsv(rows, bioproject_columns(rows)))
    console.print(f"{len(rows)} BioProjects matched · full table: [cyan]{path}[/cyan]")


def _bioproject_rows(plan: Plan) -> list[ProjectRow]:
    if plan.discovered is None:
        return []
    return BioProjectRollup(runtime.database()).rows(plan.discovered)


_STEP_ORDER = ["bioprojects", "family", "sources", "output", "gpu"]
_STEP_LABELS = {
    "bioprojects": "BioProjects",
    "family": "Feature space",
    "sources": "Sources",
    "output": "Output path",
    "gpu": "GPU",
    "submit": "Submit",
}

# BioProjects/feature space/sources have no single sane value to fall back to if
# skipped (which BioProjects? which sources?) -- Submit blocks and sends you back to
# the first one left blank. Output path and GPU always carry a visible default
# (plan_dir/cohort.biom, CPU), so skipping them just keeps what's shown.
_REQUIRED_IF_INTERACTIVE = {"bioprojects", "family", "sources"}


class _Back:
    """Sentinel a step function returns on Left arrow/Ctrl-C: step back one screen,
    not unwind the whole chain."""


_BACK = _Back()


class _Forward:
    """Sentinel a step function returns on Right arrow: move to the next screen
    WITHOUT recording an answer for this one (any earlier answer is left alone)."""


_FORWARD = _Forward()


class _Auto:
    """Sentinel a step function returns when it had only one possible value and
    resolved without asking."""

    def __init__(self, value):
        self.value = value


_NAV_HINT = "(← back · → skip · ↑↓ choose · Enter confirm)"


def _ask_with_nav(question: questionary.Question):
    """select/checkbox/confirm never bind Escape or Left/Right to anything (only
    Ctrl-C quits via KeyboardInterrupt), so both arrows are free to mean step
    navigation, decoupled from actually answering: Left steps back, Right skips
    forward without recording a value. Not used for text prompts, where Left/Right
    already move the cursor -- see _ask_text_with_nav.

    confirm()'s Application already merges its bindings into a read-only
    _MergedKeyBindings (no .add()), unlike select/checkbox's plain KeyBindings --
    merge_key_bindings handles both uniformly instead of mutating in place."""
    extra = KeyBindings()
    extra.add(Keys.Left, eager=True)(lambda event: event.app.exit(result=_BACK))
    extra.add(Keys.Right, eager=True)(lambda event: event.app.exit(result=_FORWARD))
    question.application.key_bindings = merge_key_bindings(
        [question.application.key_bindings, extra])
    return question.ask()


def _ask_text_with_nav(question: questionary.Question):
    """Left/Right already move the text cursor, so they only mean step-navigation
    at the boundary (cursor at the very start/end) -- anywhere else they still edit
    the path like normal."""
    extra = KeyBindings()

    @extra.add(Keys.Left, eager=True)
    def _left(event):
        buffer = event.app.current_buffer
        if buffer.cursor_position == 0:
            event.app.exit(result=_BACK)
        else:
            buffer.cursor_left()

    @extra.add(Keys.Right, eager=True)
    def _right(event):
        buffer = event.app.current_buffer
        if buffer.cursor_position == len(buffer.text):
            event.app.exit(result=_FORWARD)
        else:
            buffer.cursor_right()

    question.application.key_bindings = merge_key_bindings(
        [question.application.key_bindings, extra])
    return question.ask()


def _continue(plan: Plan, plan_dir: Path) -> bool:
    """The full run chain as a back/forward-able wizard. Returns whether a job was
    actually submitted, so the caller knows this plan is now spent."""
    return _run_wizard(plan, plan_dir, _STEP_ORDER)


def _run_wizard(plan: Plan, plan_dir: Path, steps: list[str]) -> bool:
    """Walks `steps` (a subset of _STEP_ORDER) plus a trailing "submit" screen as a
    back/forward-able wizard. Left steps back one screen; Right moves forward WITHOUT
    requiring an answer on the current screen (Claude's own tab-bar navigation is the
    model here: arrows move between tabs, Enter commits within one). Reaching Submit
    with a required screen still blank jumps back to the first one, with a one-line
    warning, instead of silently refusing or discarding progress.

    A step with only one possible value (e.g. a single feature space) auto-resolves
    without asking and is indistinguishable from a real answer here -- nothing ever
    "goes back into" it on purpose, since re-asking a single-option step is a no-op
    that immediately advances again."""
    answers: dict = {}
    if "output" in steps:
        answers["output"] = plan_dir / "cohort.biom"
    if "gpu" in steps:
        answers["gpu"] = False
    chain = steps + ["submit"]
    index = 0
    warning = None
    while True:
        step = chain[index]
        if step == "submit":
            missing = [name for name in steps
                      if name in _REQUIRED_IF_INTERACTIVE and name not in answers]
            if missing:
                index = chain.index(missing[0])
                warning = f"Complete {_STEP_LABELS[missing[0]]} before submitting"
                continue
            breadcrumb = _breadcrumb_text(chain, answers, step)
            confirmed = _ask_with_nav(questionary.select(
                f"{breadcrumb}\nSubmit this cohort build?", choices=["Yes", "No"],
                default="Yes", erase_when_done=True,
                instruction="(← back to review · ↑↓ choose · Enter confirm)"))
            if confirmed == "Yes":
                _submit(plan_dir, answers["sources"], answers["output"], answers["gpu"])
                return True
            index = max(index - 1, 0)
            continue
        breadcrumb = _breadcrumb_text(chain, answers, step)
        if warning:
            breadcrumb = f"⚠ {warning}\n{breadcrumb}"
            warning = None
        result = _ASK_STEP[step](plan, plan_dir, answers, breadcrumb)
        if result is _BACK:
            if index == 0:
                return False
            index -= 1
            continue
        if result is _FORWARD:
            index = min(index + 1, len(chain) - 1)
            continue
        answers[step] = result.value if isinstance(result, _Auto) else result
        index = min(index + 1, len(chain) - 1)


def _breadcrumb_text(steps: list[str], answers: dict, current: str) -> str:
    """Each step's prompt is rendered with erase_when_done=True, so this line is
    the ONLY trace of a finished screen left on terminal -- past answers show here
    as a checkmark + short value instead of a separate permanent print, which is
    what makes consecutive steps redraw in place instead of scrolling."""
    parts = []
    for name in steps:
        label = _STEP_LABELS[name]
        if name == current:
            parts.append(f"› {label}")
        elif name in answers:
            parts.append(f"✓ {label} ({_display(name, answers[name])})")
        else:
            parts.append(label)
    return "   ".join(parts)


def _display(name: str, value) -> str:
    if name == "bioprojects":
        selected = value.selected_bioprojects
        return f"{len(selected)} selected" if selected else "all"
    if name == "sources":
        return ", ".join(source.name for source in value)
    if name == "output":
        return value.name
    if name == "gpu":
        return "GPU" if value else "CPU"
    return str(value)


def _post_run() -> bool:
    """Shown once a plan has been submitted -- Continue/Refine/Discard no longer
    apply to a spent plan. Returns whether to start a new question (True) or end
    the session (False)."""
    while True:
        choice = questionary.select("What now?",
                                    choices=["New question", "Load question", "Quit"]).ask()
        if choice == "New question":
            return True
        if choice == "Load question":
            path = _pick_plan()
            if path is not None:
                _load(path)
            continue
        return False


def _select_bioprojects(plan: Plan, plan_dir: Path, breadcrumb: str = "") -> Plan | None:
    """Recall-first discovery means the same project can satisfy one criterion,
    several, or none the researcher actually meant -- the researcher decides
    which to keep, not the system (see the explain design). Small cohorts pick
    in the terminal; big ones are decided outside it (by hand or with an AI agent
    reading projects.tsv, written by _write_bioproject_table) and loaded back as a
    plain accession list. Every BioProject starts UNCHECKED in the picker: opt in,
    don't deselect.

    `breadcrumb` is empty when called from `_load`'s upfront narrowing, outside
    the wizard chain -- there is no run of steps to show a position in yet."""
    rows = _bioproject_rows(plan)
    if not rows:
        return plan
    prefix = f"{breadcrumb}\n" if breadcrumb else ""
    how = _ask_with_nav(questionary.select(
        f"{prefix}How do you want to pick?", choices=["Pick here", "Load from file"],
        erase_when_done=True, instruction=_NAV_HINT))
    if how is _FORWARD:
        return _FORWARD
    if how is _BACK or how is None:
        return None
    if how == "Pick here":
        choices = [questionary.Choice(title=bioproject_choice_label(row), value=row.project,
                                      checked=False)
                   for row in rows]
        selected = _ask_with_nav(questionary.checkbox(
            f"{prefix}Which BioProjects to include?", choices=choices, style=_PICKER_STYLE,
            erase_when_done=True,
            instruction="(Space toggle · ↑↓ move · ← back · → skip · Enter confirm)"))
    else:
        selected = _selection_from_file({row.project for row in rows}, plan_dir, prefix)
    if selected is _FORWARD:
        return _FORWARD
    if selected is _BACK or not selected:
        return None
    narrowed = dataclasses.replace(plan, selected_bioprojects=frozenset(selected))
    narrowed.save(plan_dir / "plan.json")
    return narrowed


def _selection_from_file(known: set[str], plan_dir: Path, prefix: str = ""):
    """Re-prompts until the file exists and every accession in it was actually
    matched -- an AI-written list can hold a typo or an invented accession, and
    silently dropping it would build a different cohort than the one asked for."""
    default = str(plan_dir / "selection.txt")
    while True:
        answer = _ask_text_with_nav(questionary.text(
            f"{prefix}Selection file\n", default=default, erase_when_done=True))
        if answer in (_BACK, _FORWARD):
            return answer
        if not answer:
            return None
        path = Path(answer).expanduser()
        if not path.is_file():
            console.print(f"[red]No such file:[/red] {path}")
            continue
        picked = parse_selection(path.read_text())
        unknown = [accession for accession in picked if accession not in known]
        if unknown:
            console.print(f"[red]Not in this cohort's BioProjects:[/red] {', '.join(unknown)}")
            continue
        return picked


def _ask_bioprojects_step(plan: Plan, plan_dir: Path, answers: dict, breadcrumb: str):
    if not _bioproject_rows(plan):
        return _Auto(plan)
    narrowed = _select_bioprojects(plan, plan_dir, breadcrumb)
    if narrowed is _FORWARD:
        return _FORWARD
    return _BACK if narrowed is None else narrowed


def _ask_family_step(plan: Plan, plan_dir: Path, answers: dict, breadcrumb: str):
    narrowed = answers.get("bioprojects", plan)
    families = _families(narrowed)
    if len(families) == 1:
        return _Auto(families[0])
    chosen = _ask_with_nav(questionary.select(
        f"{breadcrumb}\nWhich feature space?", choices=families,
        default=answers.get("family"), erase_when_done=True, instruction=_NAV_HINT))
    if chosen is _FORWARD:
        return _FORWARD
    return _BACK if chosen is None else chosen


def _ask_sources_step(plan: Plan, plan_dir: Path, answers: dict, breadcrumb: str):
    sources = _sources_of(ProfilerFamily[answers["family"]])
    if len(sources) == 1:
        return _Auto(sources)
    prior = {source.name for source in answers.get("sources", [])}
    choices = [questionary.Choice(title=source.name, checked=source.name in prior)
              for source in sources]
    picked = _ask_with_nav(questionary.checkbox(
        f"{breadcrumb}\nWhich sources? (order = precedence)", choices=choices,
        erase_when_done=True,
        instruction="(Space toggle · ↑↓ move · ← back · → skip · Enter confirm)"))
    if picked is _FORWARD:
        return _FORWARD
    return _BACK if picked is _BACK or not picked else [Source[name] for name in picked]


def _ask_output_step(plan: Plan, plan_dir: Path, answers: dict, breadcrumb: str):
    out = _ask_text_with_nav(questionary.text(
        f"{breadcrumb}\nWrite to\n", default=str(answers["output"]), erase_when_done=True))
    if out in (_BACK, _FORWARD):
        return out
    return _BACK if not out else Path(out)


def _ask_gpu_step(plan: Plan, plan_dir: Path, answers: dict, breadcrumb: str):
    gpu = _ask_with_nav(questionary.select(
        f"{breadcrumb}\nUse GPU acceleration for this build?",
        choices=["Yes", "No"], default="Yes" if answers["gpu"] else "No",
        erase_when_done=True, instruction=_NAV_HINT))
    if gpu is _FORWARD:
        return _FORWARD
    return _BACK if gpu is None else gpu == "Yes"


_ASK_STEP = {
    "bioprojects": _ask_bioprojects_step,
    "family": _ask_family_step,
    "sources": _ask_sources_step,
    "output": _ask_output_step,
    "gpu": _ask_gpu_step,
}


def _submit(plan_dir: Path, sources: list[Source], out: Path, gpu: bool) -> None:
    _clear_previous_run(plan_dir)
    settings = stored_settings()
    args = [sys.executable, "-m", "cohortquery.cli.worker",
           "--plan-dir", str(plan_dir), "--plan", str(plan_dir / "plan.json"),
           "--sources", ",".join(source.name for source in sources),
           "--out", str(out), "--db", str(settings["db"])]
    if gpu:
        args.append("--gpu")
    worker_cmd = shlex.join(args)
    script = jobs.write_sbatch(plan_dir, worker_cmd, gpu)
    job_id = jobs.submit(script)
    jobs.write_job_id(plan_dir, job_id)
    progress.write_submitted(plan_dir)
    progress.write_out_path(plan_dir, out)
    console.print(f"[green]Submitted SLURM job {job_id}[/green]")
    console.print(f"  squeue:  squeue -j {job_id}")
    console.print(f"  log:     tail -f {plan_dir / 'log.txt'}")
    choice = questionary.select("Watch progress now, or back to menu?",
                                choices=["Watch progress", "Back to menu"]).ask()
    if choice == "Watch progress":
        watch.watch(plan_dir, console)


def _clear_previous_run(plan_dir: Path) -> None:
    """Rerunning a plan reuses its folder, so a prior status.txt/progress.txt
    still on disk would read as this run's -- watch() would see DONE/FAILED
    before the new job even starts and bail out instantly."""
    stale = ["status.txt", "progress.txt", "report.txt", "submitted.txt", "job.id", "out.txt"]
    for name in stale:
        (plan_dir / name).unlink(missing_ok=True)
    for pattern in ("slurm-*.out", "slurm-*.err"):
        for path in plan_dir.glob(pattern):
            path.unlink()


def _families(plan: Plan) -> list[str]:
    """Only families that actually cover this cohort. Picking the family first is what
    makes the cross-family guard unreachable by construction (HLD C.0.2)."""
    covered = {source.family().name for source, count in plan.preview.by_profile_source.items()
              if count}
    return sorted(covered) or sorted(family.name for family in ProfilerFamily)


def _sources_of(family: ProfilerFamily) -> list[Source]:
    return [source for source in Source
            if source.kind() is SourceKind.PROFILE and source.family() is family]


def _show_overlap(plan: Plan) -> None:
    table = Table("source", "samples", "")
    for row in overlap_rows(plan.preview, winner=Source.METALOG_METADATA):
        table.add_row(*row)
    console.print(table)
    for query in plan.translation.queries:
        console.print(f"[dim]{query.source.name}[/dim] {query.sql}")


def _discard(plan_dir: Path) -> None:
    """The session created plan.json here itself (autosave), so the whole folder is
    disposable -- cancel a live job first, never delete files out from under it."""
    _cancel_if_running(plan_dir)
    shutil.rmtree(plan_dir)


def _discard_loaded(plan_dir: Path, keep: Path) -> None:
    """`keep` is the plan.json path the caller passed to `cohortquery load` -- a
    caller-owned input, not something this run created, so it survives; only this
    run's own artifacts (log, job files, biom) are removed."""
    _cancel_if_running(plan_dir)
    for entry in plan_dir.iterdir():
        if entry.samefile(keep):
            continue
        if entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def _job_running(job_id: str) -> bool:
    """squeue on this cluster errors outright, not just empty stdout, once a job has
    aged fully out of the queue -- so a squeue failure here means gone, not unknown."""
    try:
        return jobs.squeue_state(job_id) is not None
    except RuntimeError:
        return False


def _print_last_report(plan_dir: Path) -> None:
    status = jobs.read_status(plan_dir)
    if status not in ("DONE", "FAILED"):
        return
    report_path = plan_dir / "report.txt"
    if report_path.exists():
        console.print(report_path.read_text())
    else:
        console.print(f"[yellow]job finished ({status}) -- no report.txt[/yellow]")


def _cancel_if_running(plan_dir: Path) -> None:
    job_id = jobs.read_job_id(plan_dir)
    if job_id is None:
        return
    try:
        still_running = jobs.squeue_state(job_id) is not None
    except RuntimeError as error:
        console.print(f"[yellow]couldn't confirm job status ({error}); cancelling anyway[/yellow]")
        still_running = True
    if still_running:
        jobs.cancel(job_id)


def _load(path: Path) -> None:
    """No LLM hop -- the reproducible half of the loop. Reattaches straight to the
    live progress view if a job submitted from this same folder is still running,
    or prints its report if it already finished."""
    settings = stored_settings()
    cohortquery.config(db=settings["db"], llm="gemini", llm_key=settings.get("llm_key", ""))
    plan_dir = path.parent
    job_id = jobs.read_job_id(plan_dir)
    if job_id is not None:
        if _job_running(job_id):
            watch.watch(plan_dir, console)
        else:
            _print_last_report(plan_dir)
    plan = load_plan(path)
    if plan.selected_bioprojects is None:
        _write_bioproject_table(plan, plan_dir)
        selected = _select_bioprojects(plan, plan_dir)
        if isinstance(selected, Plan):
            plan = selected
    console.print(preview_line(plan.preview))
    while True:
        choice = questionary.select("What now?", choices=["Run it", "Discard", "Quit"]).ask()
        if choice == "Run it":
            _run_wizard(plan, plan_dir, _STEP_ORDER[1:])
        elif choice == "Discard":
            _discard_loaded(plan_dir, keep=path)
            return
        else:
            return
