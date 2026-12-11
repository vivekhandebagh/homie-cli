"""Print runs' event logs live (what `homie run`, `homie logs` and `homie map` show)."""

import time
from typing import Optional

from rich.text import Text

from .bundle import human_bytes
from .runs import RunSpec, RunState, read_events, supervisor_alive
from .ui import console


class _Printer:
    """Prints one run's output line by line, prefixed with the peer (and run label).

    Chunks can split lines anywhere, so partial lines are held until they're
    complete. Job output is printed without Rich markup so text like "[red]"
    in logs shows up literally.
    """

    def __init__(self, label: str = ""):
        self.label = label
        self.peer = ""
        self._partial = {"out": "", "err": ""}

    def _prefix(self) -> str:
        parts = [p for p in (self.label, self.peer) if p]
        return f"[{' '.join(parts)}] " if parts else ""

    def _emit(self, stream: str, line: str) -> None:
        text = Text(self._prefix(), style="dim")
        text.append(line, style="red" if stream == "err" else "")
        console.print(text)

    def feed(self, stream: str, data: str, peer: Optional[str]) -> None:
        if peer and peer != self.peer:
            self.flush()
            self.peer = peer
        buf = self._partial[stream] + data
        *lines, self._partial[stream] = buf.split("\n")
        for line in lines:
            self._emit(stream, line.rstrip("\r"))

    def note(self, markup: str) -> None:
        self.flush()
        lab = f"[dim]\\[{self.label}][/] " if self.label else ""
        console.print(lab + markup)

    def flush(self) -> None:
        for stream, rest in self._partial.items():
            if rest:
                self._emit(stream, rest)
            self._partial[stream] = ""


def _esc(s) -> str:
    return str(s).replace("[", "\\[")


def _render(e: dict, p: _Printer, show_build: bool) -> Optional[dict]:
    """Print one event; returns it if it ends the run."""
    k, d = e.get("k"), e.get("d", "")
    if k in ("out", "err"):
        p.feed(k, d, e.get("peer"))
    elif k == "build":
        if show_build:
            p.note(f"[dim]  {_esc(e.get('peer', ''))} build │ {_esc(d)}[/]")
    elif k == "info":
        p.note(f"[cyan]●[/] {_esc(d)}")
    elif k == "start":
        p.note(f"[green]▶[/] {_esc(d)}")
    elif k == "wait":
        p.note(f"[yellow]⏳[/] {_esc(d)}")
    elif k == "warn":
        p.note(f"[yellow]⚠ {_esc(d)}[/]")
    elif k == "ckpt":
        p.note(f"[dim]💾 checkpoint saved locally: {_esc(d)}[/]")
    elif k == "end":
        p.flush()
        return e
    return None


def print_end(spec: RunSpec, state: Optional[RunState], end: dict, label: str = "") -> int:
    status = end.get("status")
    outputs = end.get("outputs") or []
    lab = f"[dim]\\[{label}][/] " if label else ""
    if status == "succeeded":
        took = end.get("runtime")
        line = f"{lab}[bold green]✓ Done[/]" + (f" in {_dur(took)}" if took else "")
        if state and len(state.attempts) > 1:
            line += f" [dim](after {len(state.attempts)} attempts)[/]"
        console.print(line)
    elif status == "killed":
        console.print(f"{lab}[yellow]✗ Killed[/]")
    else:
        console.print(f"{lab}[bold red]✗ Failed:[/] [red]{_esc(end.get('d') or 'unknown error')}[/]")
    if outputs:
        shown = ", ".join(outputs[:8]) + (f" (+{len(outputs) - 8} more)" if len(outputs) > 8 else "")
        console.print(f"{lab}[dim]Saved: {_esc(shown)}[/]")
    if end.get("checkpoints"):
        console.print(f"{lab}[dim]Checkpoints: homie pull {spec.run_id}[/]")
    if status == "succeeded":
        return 0
    code = end.get("exit_code")
    return code if isinstance(code, int) and code > 0 else 1


def _dur(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{seconds:.1f}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def follow(run_ids: list[str], show_build: bool = True, from_start: bool = True) -> int:
    """Print the runs' events until all of them end. Returns an exit code."""
    labels = {}
    for rid in run_ids:
        spec = RunSpec.load(rid)
        labels[rid] = (spec.label or rid) if len(run_ids) > 1 else ""
    printers = {rid: _Printer(labels[rid]) for rid in run_ids}
    offsets = {rid: 0 for rid in run_ids}
    codes: dict[str, int] = {}
    last_alive_check = time.time()

    if not from_start:
        for rid in run_ids:
            _, offsets[rid] = read_events(rid, 0)

    while len(codes) < len(run_ids):
        progressed = False
        for rid in run_ids:
            if rid in codes:
                continue
            events, offsets[rid] = read_events(rid, offsets[rid])
            for e in events:
                progressed = True
                end = _render(e, printers[rid], show_build)
                if end:
                    codes[rid] = print_end(RunSpec.load(rid), RunState.load(rid), end, labels[rid])
                    break
        if not progressed:
            if time.time() - last_alive_check > 5:
                last_alive_check = time.time()
                for rid in run_ids:
                    if rid in codes:
                        continue
                    state = RunState.load(rid)
                    if state and not state.terminal and not supervisor_alive(state):
                        # Final check: it may have just finished
                        events, offsets[rid] = read_events(rid, offsets[rid])
                        if any(e.get("k") == "end" for e in events):
                            for e in events:
                                _render(e, printers[rid], show_build)
                            codes[rid] = 0 if RunState.load(rid).status == "succeeded" else 1
                            continue
                        printers[rid].note(
                            f"[yellow]The run's background process stopped. Continue it with: homie resume {rid}[/]"
                        )
                        codes[rid] = 1
            time.sleep(0.25)
    return max(codes.values(), default=0)


def status_line(spec: RunSpec, state: Optional[RunState]) -> tuple[str, str]:
    """(status text with markup, detail) for tables."""
    if state is None:
        return "[dim]unknown[/]", ""
    s = state.status
    color = {
        "succeeded": "green", "failed": "red", "killed": "yellow", "running": "cyan",
        "queued": "yellow", "uploading": "cyan", "starting": "cyan",
    }.get(s, "white")
    text = f"[{color}]{s}[/]"
    if not state.terminal and not supervisor_alive(state):
        text += " [red](stopped)[/]"
    detail = state.message if not state.terminal else (state.error or "")
    if state.terminal and state.outputs:
        detail = detail or f"{len(state.outputs)} file(s) saved"
    return text, detail


def ckpt_summary(state: Optional[RunState]) -> str:
    if not state or not state.checkpoints:
        return "-"
    total = sum(size for _, size in state.checkpoints.values())
    return f"{len(state.checkpoints)} ({human_bytes(total)})"
