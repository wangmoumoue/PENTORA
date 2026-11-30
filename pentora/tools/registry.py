"""All built-in tool adapters."""

from .collection import COLLECTION_TOOLS
from .offline import OFFLINE_TOOLS

TOOLS = {**OFFLINE_TOOLS, **COLLECTION_TOOLS}
