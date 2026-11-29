"""Dashboard subpackage for historical research inspection."""

from . import service
from .app import candlestick_figure, equity_dataframe, load_broker

__all__ = ["candlestick_figure", "equity_dataframe", "load_broker", "service"]
