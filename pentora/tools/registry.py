"""All built-in tool adapters."""

from .collection import COLLECTION_TOOLS
from .internal import INTERNAL_TOOLS
from .mcp import MCP_TOOLS
from .offline import OFFLINE_TOOLS
from .security import SECURITY_TOOLS

TOOLS = {
    **OFFLINE_TOOLS, **COLLECTION_TOOLS, **SECURITY_TOOLS,
    **INTERNAL_TOOLS, **MCP_TOOLS,
}
