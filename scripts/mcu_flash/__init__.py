"""Standalone Klipper MCU flasher: inventory -> plan -> build -> apply -> confirm.

A plan is decided in full before any write; nothing is written unless every board in
it passed its checks. Run as a subprocess (`python3 -m mcu_flash`), never imported by
the UI process: flashing needs sudo and must survive a UI restart.
"""
