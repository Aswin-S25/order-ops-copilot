"""Every tool the assistant can be offered. Each spec is checked when this module loads."""

from tools.email import SEND_EMAIL
from tools.orders import GET_ORDER, GET_SHIPMENTS, LIST_RECENT_ORDERS
from tools.policies import SEARCH_POLICIES
from tools.refunds import CREATE_REFUND_TOOL, GET_REFUND_ELIGIBILITY
from tools.registry import Registry

REGISTRY = Registry(
    [
        GET_ORDER,
        LIST_RECENT_ORDERS,
        GET_SHIPMENTS,
        GET_REFUND_ELIGIBILITY,
        SEARCH_POLICIES,
        CREATE_REFUND_TOOL,
        SEND_EMAIL,
    ]
)
