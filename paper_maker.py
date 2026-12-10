"""Simulate a maker-order lifecycle with a synthetic binary market."""

from dataclasses import dataclass, field
from decimal import Decimal


@dataclass(frozen=True)
class Fill:
    price: Decimal
    quantity: int


@dataclass
class OrderTracker:
    order_id: str
    limit_price: Decimal
    quantity: int
    fills: dict[str, Fill] = field(default_factory=dict, init=False)
    canceled: bool = field(default=False, init=False)

    def __post_init__(self):
        if not Decimal(0) < self.limit_price < Decimal(1) or self.quantity < 1:
            raise ValueError("Use a price between zero and one and a positive quantity.")

    @property
    def total_filled(self):
        return sum(fill.quantity for fill in self.fills.values())

    @property
    def remaining(self):
        return self.quantity - self.total_filled

    @property
    def average_fill_price(self):
        if not self.total_filled:
            return None
        return sum(fill.price * fill.quantity for fill in self.fills.values()) / self.total_filled

    @property
    def status(self):
        if self.canceled:
            return "canceled"
        if not self.remaining:
            return "filled"
        return "partially filled" if self.fills else "open"

    def record_fill(self, fill_id, price, quantity):
        fill = Fill(price, quantity)
        if fill_id in self.fills:
            if self.fills[fill_id] != fill:
                raise ValueError("An existing fill ID has different details.")
            return
        if self.canceled or not 0 < quantity <= self.remaining:
            raise ValueError("The order cannot accept this fill quantity.")
        if not Decimal(0) < price <= self.limit_price:
            raise ValueError("A buy cannot fill above its limit price.")
        self.fills[fill_id] = fill

    def cancel(self):
        if self.remaining:
            self.canceled = True


def main():
    order = OrderTracker("example-order", Decimal("0.44"), 10)
    print(f"{order.order_id}: {order.status} ({order.quantity} contracts)")
    order.record_fill("example-fill-1", Decimal("0.42"), 2)
    order.record_fill("example-fill-2", Decimal("0.44"), 3)
    print(f"{order.status}: {order.total_filled} filled at {order.average_fill_price}")
    order.cancel()
    print(f"{order.status}: {order.remaining} contracts withdrawn")


if __name__ == "__main__":
    main()
