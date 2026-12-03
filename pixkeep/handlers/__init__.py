"""Telegram handlers, one Router per area."""
from aiogram import Router

from pixkeep.handlers import history, intake, queue, settings, start


def routers() -> list[Router]:
    """Commands, menu buttons and comment/rename input precede folder-name input."""
    return [start.router, settings.router, history.router, queue.router, intake.router]
