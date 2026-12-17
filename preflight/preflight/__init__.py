"""Shared image-mirror preflight primitives."""

from .checker import Result, check_images
from .mirrors import Rule, load_rules, resolve

__all__ = ["Result", "Rule", "check_images", "load_rules", "resolve"]
