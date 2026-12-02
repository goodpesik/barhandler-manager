"""Local multi-bank POS-terminal emulator for barhandler-manager.

Speaks the *terminal* side of every ECR protocol the manager supports, so it
can discover, register and charge an emulated terminal exactly as it would
real hardware — no device required:

  - SSI ECR JSON       Monobank / generic SSI            (ssi_terminal)
  - PrivatBank JSON    PrivatBank                        (privat_terminal)
  - BPOS1 / Light      Bank Pivdenny / Sense (Alfa)      (bpos_terminal)
  - Oschad ECR         Oschadbank                        (oschad_terminal)

Printec PosAPI terminals have no emulator; tests/test_printec.py drives the
adapter against a scripted fake terminal.

`python -m emulator` lets you pick a bank at startup and switch banks while
idle. Every Purchase pops an approve / decline / cancel menu.

Printer-side emulators live alongside:
  - `python -m emulator.printer`        ESC/POS receipt printer (RAW 9100)
  - `python -m emulator.label_printer`  TSPL label printer (RAW 9100)
  - `python -m emulator.zebra_label_printer`  Zebra LP 2824 Plus, ZPL II + EPL2 (RAW 9100)
  - `python -m emulator.fiscal_epos`    Epson RT fiscal printer (HTTP)

Run locally only (test tool). Not imported by the manager app.
"""
