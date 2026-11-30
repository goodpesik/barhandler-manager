"""Interactive runner for the Zebra LP 2824 Plus emulator (ZPL II + EPL2).

    python -m emulator.zebra_label_printer          # RAW 9100, viewer on :8091
    python -m emulator.zebra_label_printer --register printers.json

Acts as a network Zebra **label** printer: the manager prints to it over
RAW/9100 and every ZPL / EPL2 label is shown on a live web page — open the
viewer URL and each label appears as it's "printed", newest on top. Nothing
is written to disk; labels live in memory only.

Mirrors `emulator.label_printer` (the TSPL label emulator) — same viewer,
ports convention and flags; the device side is `zebra_printer` instead of
`tspl_printer`. One addition: a TSPL job pauses the printer like a real
LP 2824 Plus, the viewer shows the pause and its «Feed» button resumes it.

Local test tool only.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from rich.panel import Panel
from rich.text import Text

from .escpos_printer import PrinterState, Receipt
from .label_printer import API_KEY, _self_register, console, start_web_thread
from .zebra_printer import MAX_WIDTH_DOTS, MODEL, ZebraState, start_server_thread

TITLE = "BarHandler — емулятор Zebra LP 2824 Plus"
HEADER = "BarHandler Zebra emulator"


def _banner(args, web_url: str) -> None:
    body = Text()
    body.append(f"Zebra {MODEL} (ZPL II + EPL2, 203 dpi, {MAX_WIDTH_DOTS} dots) — device side\n\n",
                style="bold yellow")
    body.append("RAW/9100 sink   ", style="dim")
    body.append(f"{args.host}:{args.port}\n", style="bold green")
    body.append("Live viewer     ", style="dim")
    body.append(f"{web_url}\n\n", style="bold green")
    body.append("Register it in the manager — discovery scans the LAN, so\n", style="dim")
    body.append("bind to 0.0.0.0 and run discover, then register as a label:\n", style="dim")
    body.append(
        f'  curl -s -X POST http://127.0.0.1:{args.manager_port}/devices/discover \\\n'
        f'    -H "X-Api-Key: {API_KEY}" | jq\n'
        f'  # copy the network printer\'s id, then:\n'
        f'  curl -X POST http://127.0.0.1:{args.manager_port}/devices/register \\\n'
        f'    -H "X-Api-Key: {API_KEY}" -H "Content-Type: application/json" \\\n'
        f'    -d \'{{"id":"<id>","kind":"label","protocol":"{args.protocol}",'
        f'"paper_width":{args.label_width},"label_height":{args.label_height},'
        f'"label_gap":{args.gap:g}}}\'\n'
        f'  # every label job prints on this registered paper size\n\n',
        style="yellow",
    )
    body.append("Localhost (no LAN)? ", style="dim")
    body.append("--register printers.json", style="bold")
    body.append(" seeds it directly (restart manager).\n", style="dim")
    console.print(Panel(body, title="🏷️  BARHANDLER ZEBRA EMULATOR", border_style="yellow"))


def main() -> None:
    parser = argparse.ArgumentParser(description="Zebra LP 2824 Plus emulator (ZPL II + EPL2)")
    parser.add_argument("--host", default="0.0.0.0",
                        help="bind address for the RAW/9100 sink (0.0.0.0 so "
                             "the manager's LAN discovery can find it)")
    parser.add_argument("--port", type=int, default=9100)
    parser.add_argument("--web-host", default="127.0.0.1")
    parser.add_argument("--web-port", type=int, default=8091)
    parser.add_argument("--manager-port", type=int, default=9999)
    parser.add_argument("--protocol", choices=("zpl", "epl"), default="zpl",
                        help="language for the register hint / --register entry")
    parser.add_argument("--label-width", type=int, default=58,
                        help="label paper width mm (register hint / --register entry)")
    parser.add_argument("--label-height", type=int, default=40,
                        help="label paper height mm (register hint / --register entry)")
    parser.add_argument("--gap", type=float, default=2.0,
                        help="gap between labels mm (register hint)")
    parser.add_argument("--register", metavar="PRINTERS_JSON", default=None,
                        help="seed a network Zebra label-printer registration into "
                             "this printers.json (localhost flow; restart manager)")
    args = parser.parse_args()

    logging.basicConfig(
        filename="zebra-emulator.log",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    state = PrinterState()
    zebra = ZebraState()

    def _notify(rec: Receipt) -> None:
        console.print(
            f"   [bold yellow]🏷️  #{rec.id}[/]  {rec.paper_mm}мм · "
            f"{rec.width}×{rec.height}px"
        )

    state.on_notify(_notify)

    requested_port = args.port
    args.port = start_server_thread(args.host, args.port, state, zebra)
    if args.port != requested_port:
        console.print(
            f"[yellow]⚠ RAW-порт {requested_port} зайнятий — слухаю на "
            f"{args.port}[/] (дискавер сканує 9100–9102, тож знайде обидва)."
        )
    web = start_web_thread(args.web_host, args.web_port, state, zebra,
                           title=TITLE, header=HEADER)
    if web.server_port != args.web_port:
        console.print(
            f"[yellow]⚠ Веб-порт {args.web_port} зайнятий — вʼюер на "
            f"{web.server_port}[/]."
        )
    web_url = f"http://{args.web_host}:{web.server_port}"

    if args.register:
        # The registered paper: every label job prints at this size.
        pid = _self_register(Path(args.register), "127.0.0.1", args.port,
                             args.label_width, args.label_height, args.gap, protocol=args.protocol, name="Zebra Emulator")
        console.print(f"[green]Registered[/] id=[bold]{pid}[/] → {args.register} "
                      f"(restart the manager to load it)\n")

    _banner(args, web_url)
    console.print("[dim]Чекаю на друк етикеток… (Ctrl-C — вихід)[/]\n")
    try:
        import time
        while True:
            time.sleep(3600)
    except (KeyboardInterrupt, EOFError):
        console.print("\n[dim]Вихід.[/]")


if __name__ == "__main__":
    main()
