"""Menu, MenuCategory, MenuItem and its option groups (modifiers)."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TenantMixin, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.restaurant import Restaurant


class Menu(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    __tablename__ = "menu"

    restaurant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("restaurant.id", ondelete="CASCADE"), index=True, nullable=False
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    restaurant: Mapped[Restaurant] = relationship(back_populates="menus")
    categories: Mapped[list[MenuCategory]] = relationship(
        back_populates="menu", cascade="all, delete-orphan", order_by="MenuCategory.sort_order"
    )


class MenuCategory(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    __tablename__ = "menu_category"

    menu_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("menu.id", ondelete="CASCADE"), index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    menu: Mapped[Menu] = relationship(back_populates="categories")
    items: Mapped[list[MenuItem]] = relationship(
        back_populates="category", cascade="all, delete-orphan", order_by="MenuItem.sort_order"
    )


class MenuItem(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    __tablename__ = "menu_item"
    __table_args__ = (
        CheckConstraint("price_minor >= 0", name="price_non_negative"),
        UniqueConstraint("restaurant_id", "code"),
    )

    restaurant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("restaurant.id", ondelete="CASCADE"), index=True, nullable=False
    )
    category_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("menu_category.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # Short human-friendly code shown to the model in the menu index, e.g. "M04".
    code: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    # Money is integer minor units (1250 = $12.50) plus an ISO currency code.
    price_minor: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="USD", nullable=False)
    tags: Mapped[list[str]] = mapped_column(ARRAY(String(40)), default=list, nullable=False)
    allergens: Mapped[list[str]] = mapped_column(ARRAY(String(40)), default=list, nullable=False)
    calories: Mapped[int | None] = mapped_column(Integer)
    image_url: Mapped[str | None] = mapped_column(String(2048))
    is_available: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    category: Mapped[MenuCategory] = relationship(back_populates="items")
    option_groups: Mapped[list[MenuItemOptionGroup]] = relationship(
        back_populates="item", cascade="all, delete-orphan", order_by="MenuItemOptionGroup.sort_order"
    )


class MenuItemOptionGroup(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    """A modifier group such as "Doneness" (pick exactly 1) or "Add-ons" (pick 0 to 5)."""

    __tablename__ = "menu_item_option_group"
    __table_args__ = (
        CheckConstraint("min_select >= 0", name="min_select_non_negative"),
        CheckConstraint("max_select >= min_select AND max_select >= 1", name="max_select_valid"),
    )

    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("menu_item.id", ondelete="CASCADE"), index=True, nullable=False
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    min_select: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_select: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    item: Mapped[MenuItem] = relationship(back_populates="option_groups")
    options: Mapped[list[MenuItemOption]] = relationship(
        back_populates="group", cascade="all, delete-orphan", order_by="MenuItemOption.sort_order"
    )

    @property
    def required(self) -> bool:
        return self.min_select > 0


class MenuItemOption(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    __tablename__ = "menu_item_option"

    group_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("menu_item_option_group.id", ondelete="CASCADE"), index=True, nullable=False
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    price_delta_minor: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_available: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    group: Mapped[MenuItemOptionGroup] = relationship(back_populates="options")
