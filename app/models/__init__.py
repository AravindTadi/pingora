"""SQLAlchemy models. Importing this package registers every table on ``Base.metadata``."""

from app.models.access import ApiKey, Role
from app.models.base import Base
from app.models.conversation import (
    Cart,
    Conversation,
    ConversationStatus,
    Customer,
    Message,
    MessageDirection,
    MessageRole,
)
from app.models.menu import Menu, MenuCategory, MenuItem, MenuItemOption, MenuItemOptionGroup
from app.models.order import (
    Actor,
    Order,
    OrderItem,
    OrderStatus,
    OrderStatusHistory,
    OutboxEvent,
    PaymentMethod,
    PaymentStatus,
)
from app.models.printing import PrintJob, PrintJobReason, PrintJobStatus, PrintStation
from app.models.restaurant import (
    ChannelAccount,
    ChannelAccountStatus,
    ChannelType,
    FulfillmentType,
    OperatingHours,
    Restaurant,
    Tenant,
    TenantStatus,
)

# Tables NOT under row-level security: they are read before the tenant is known.
ROUTING_TABLES = ("tenant", "restaurant", "channel_account")

__all__ = [
    "ROUTING_TABLES",
    "Actor",
    "ApiKey",
    "Base",
    "Cart",
    "ChannelAccount",
    "ChannelAccountStatus",
    "ChannelType",
    "Conversation",
    "ConversationStatus",
    "Customer",
    "FulfillmentType",
    "Menu",
    "MenuCategory",
    "MenuItem",
    "MenuItemOption",
    "MenuItemOptionGroup",
    "Message",
    "MessageDirection",
    "MessageRole",
    "OperatingHours",
    "Order",
    "OrderItem",
    "OrderStatus",
    "OrderStatusHistory",
    "OutboxEvent",
    "PaymentMethod",
    "PaymentStatus",
    "PrintJob",
    "PrintJobReason",
    "PrintJobStatus",
    "PrintStation",
    "Restaurant",
    "Role",
    "Tenant",
    "TenantStatus",
]
