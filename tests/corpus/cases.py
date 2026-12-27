"""The corpus. Expected lines come from reading the code, not from the tool.

Do not change an expectation because whenbroke disagrees with it.
"""

from __future__ import annotations

from .build import Case, Commit, Line, chore

PYPROJECT = '[tool.pytest.ini_options]\npythonpath = ["."]\n'


def start(files: dict[str, str]) -> Commit:
    return Commit("Initial version", {"pyproject.toml": PYPROJECT, "README.md": "# Demo\n", **files})


CASES: list[Case] = []


def add(name: str, test: str, *commits: Commit, **answer) -> None:
    CASES.append(Case(name, test, commits, **answer))


# --- one changed line -------------------------------------------------------

add(
    "off_by_one", "tests/test_paging.py::test_second_page",
    start({
        "paging.py": '''\
def page(items, number, size):
    start = (number - 1) * size
    end = start + size
    return items[start:end]
''',
        "tests/test_paging.py": '''\
from paging import page


def test_second_page():
    assert page(list(range(10)), 2, 3) == [3, 4, 5]
''',
    }),
    chore("Describe paging"),
    chore("Add contributing guide"),
    Commit("Make the end index inclusive", edits=(
        ("paging.py", "end = start + size", "end = start + size - 1"),), bug=True),
    chore("Add changelog"),
    Commit("Add page count", edits=(("paging.py", "def page(", '''\
def page_count(items, size):
    return -(-len(items) // size)


def page('''),)),
    chore("Fix typo in guide"),
    cause=Line("paging.py", "end = start + size - 1"),
)

add(
    "lost_copy", "tests/test_basket.py::test_totals",
    start({
        "basket.py": '''\
def with_shipping(lines, fee):
    result = list(lines)
    result.append(("shipping", fee))
    return result


def totals(lines, fee):
    shipped = with_shipping(lines, fee)
    goods = sum(price for _, price in lines)
    return goods, sum(price for _, price in shipped)
''',
        "tests/test_basket.py": '''\
from basket import totals


def test_totals():
    assert totals([("tea", 10), ("cup", 7)], 5) == (17, 22)
''',
    }),
    chore("Explain fees"),
    chore("Add screenshots"),
    chore("Document totals"),
    Commit("Avoid a needless copy", edits=(
        ("basket.py", "result = list(lines)", "result = lines"),), bug=True),
    chore("Update screenshots"),
    cause=Line("basket.py", "result = lines"),
    # Both names have equal values until the append reaches the caller's list.
    observed=Line("basket.py", 'result.append(("shipping", fee))'),
)

add(
    "default_argument", "tests/test_invoice.py::test_total",
    start({
        "invoice.py": '''\
def format_price(value, digits=2):
    return f"{value:.{digits}f} EUR"


def invoice_total(prices):
    total = sum(prices)
    return format_price(total)
''',
        "tests/test_invoice.py": '''\
from invoice import invoice_total


def test_total():
    assert invoice_total([1.25, 2.5]) == "3.75 EUR"
''',
    }),
    chore("Add invoice example"),
    Commit("Show whole amounts by default", edits=(
        ("invoice.py", "digits=2", "digits=0"),), bug=True),
    chore("Add invoice footer text"),
    chore("Add tax notes"),
    chore("Add address notes"),
    chore("Add logo notes"),
    chore("Add font notes"),
    cause=Line("invoice.py", "def format_price(value, digits=0):"),
    # An argument is first seen in the call, and the call is made here.
    observed=Line("invoice.py", "return format_price(total)"),
)

add(
    "flipped_condition", "tests/test_packing.py::test_full_boxes",
    start({
        "packing.py": '''\
def pack(weights, limit):
    boxes = []
    current = 0
    for weight in weights:
        if current + weight <= limit:
            current += weight
        else:
            boxes.append(current)
            current = weight
    boxes.append(current)
    return boxes
''',
        "tests/test_packing.py": '''\
from packing import pack


def test_full_boxes():
    assert pack([3, 4, 2, 5, 5, 1], 10) == [9, 10, 1]
''',
    }),
    chore("Add box sizes"),
    chore("Add carrier list"),
    chore("Add pallet notes"),
    chore("Add label notes"),
    Commit("Leave some room in every box", edits=(
        ("packing.py", "weight <= limit", "weight < limit"),), bug=True),
    chore("Add returns notes"),
    chore("Add customs notes"),
    cause=Line("packing.py", "if current + weight < limit:"),
)

add(
    "rounding", "tests/test_split.py::test_split_bill",
    start({
        "split.py": '''\
def split_bill(total, people):
    share = round(total / people, 2)
    rest = round(total - share * (people - 1), 2)
    return [share] * (people - 1) + [rest]
''',
        "tests/test_split.py": '''\
from split import split_bill


def test_split_bill():
    assert split_bill(20, 3) == [6.67, 6.67, 6.66]
''',
    }),
    chore("Add tipping notes"),
    Commit("Never charge more than the exact share", edits=(
        ("split.py", "round(total / people, 2)", "int(total / people * 100) / 100"),), bug=True),
    chore("Add currency notes"),
    chore("Add group notes"),
    cause=Line("split.py", "share = int(total / people * 100) / 100"),
)

add(
    "swapped_arguments", "tests/test_payout.py::test_payout",
    start({
        "payout.py": '''\
def subtract_fee(amount, fee):
    return amount - fee


def payout(sales, fee):
    amount = sum(sales)
    net = subtract_fee(amount, fee)
    return net
''',
        "tests/test_payout.py": '''\
from payout import payout


def test_payout():
    assert payout([30, 20], 8) == 42
''',
    }),
    chore("Add payout calendar"),
    chore("Add bank notes"),
    chore("Add fee table"),
    Commit("Tidy the payout call", edits=(
        ("payout.py", "net = subtract_fee(amount, fee)", "net = subtract_fee(fee, amount)"),), bug=True),
    chore("Add fee examples"),
    cause=Line("payout.py", "net = subtract_fee(fee, amount)"),
)

add(
    "shared_state", "tests/test_settings.py::test_calls_are_independent",
    start({
        "settings.py": '''\
DEFAULTS = {"retries": 3, "tags": []}


def build(tags):
    settings = {**DEFAULTS, "tags": list(DEFAULTS["tags"])}
    for tag in tags:
        settings["tags"].append(tag)
    return settings
''',
        "tests/test_settings.py": '''\
from settings import build


def test_calls_are_independent():
    first = build(["a"])
    second = build(["b"])
    assert first["tags"] == ["a"]
    assert second["tags"] == ["b"]
''',
    }),
    chore("List all settings"),
    chore("Explain tags"),
    Commit("Simplify building settings", edits=(
        ("settings.py", '{**DEFAULTS, "tags": list(DEFAULTS["tags"])}', "dict(DEFAULTS)"),), bug=True),
    chore("Explain retries"),
    chore("Add settings example"),
    # The first call is identical; the second starts with the first one's tag.
    cause=Line("settings.py", "settings = dict(DEFAULTS)"),
)

add(
    "missing_key", "tests/test_stock.py::test_total_units",
    start({
        "stock.py": '''\
def parse(line):
    sku, count = line.split(",")
    return {"sku": sku, "quantity": int(count)}


def total_units(lines):
    total = 0
    for line in lines:
        row = parse(line)
        total += row["quantity"]
    return total
''',
        "tests/test_stock.py": '''\
from stock import total_units


def test_total_units():
    assert total_units(["tea,3", "cup,4"]) == 7
''',
    }),
    chore("Add warehouse map"),
    chore("Add sku rules"),
    chore("Add delivery notes"),
    Commit("Use short column names", edits=(
        ("stock.py", '"quantity": int(count)', '"qty": int(count)'),), bug=True),
    chore("Add counting notes"),
    chore("Add audit notes"),
    cause=Line("stock.py", 'return {"sku": sku, "qty": int(count)}'),
)

add(
    "sort_key", "tests/test_ranking.py::test_ties_are_alphabetical",
    start({
        "ranking.py": '''\
def ranking(players):
    ranked = sorted(players, key=lambda p: (-p["score"], p["name"]))
    return [p["name"] for p in ranked]
''',
        "tests/test_ranking.py": '''\
from ranking import ranking


def test_ties_are_alphabetical():
    players = [
        {"name": "Mia", "score": 5},
        {"name": "Can", "score": 5},
        {"name": "Ada", "score": 9},
    ]
    assert ranking(players) == ["Ada", "Can", "Mia"]
''',
    }),
    chore("Add game rules"),
    Commit("Speed up ranking", edits=(
        ("ranking.py", '(-p["score"], p["name"])', '-p["score"]'),), bug=True),
    chore("Add league notes"),
    chore("Add season notes"),
    cause=Line("ranking.py", "ranked = sorted("),
)

add(
    "generator_exhausted", "tests/test_mean.py::test_mean",
    start({
        "mean.py": '''\
def mean(values):
    numbers = [float(v) for v in values]
    total = sum(numbers)
    count = sum(1 for _ in numbers)
    return total / count
''',
        "tests/test_mean.py": '''\
from mean import mean


def test_mean():
    assert mean(["1", "2", "6"]) == 3.0
''',
    }),
    chore("Add statistics notes"),
    chore("Add median notes"),
    chore("Add input format"),
    Commit("Use less memory for long inputs", edits=(
        ("mean.py", "[float(v) for v in values]", "(float(v) for v in values)"),), bug=True),
    chore("Add memory notes"),
    cause=Line("mean.py", "numbers = (float(v) for v in values)"),
)

add(
    "parametrized", "tests/test_links.py::test_slug[double-space]",
    start({
        "links.py": '''\
def slug(title):
    words = title.lower().split()
    return "-".join(words)
''',
        "tests/test_links.py": '''\
import pytest

from links import slug


@pytest.mark.parametrize(("title", "expected"), [
    pytest.param("Hello World", "hello-world", id="simple"),
    pytest.param("Hello  World", "hello-world", id="double-space"),
    pytest.param("Hello", "hello", id="one-word"),
])
def test_slug(title, expected):
    assert slug(title) == expected
''',
    }),
    chore("Add link style"),
    chore("Add redirect notes"),
    Commit("Split only on spaces", edits=(("links.py", ".split()", '.split(" ")'),), bug=True),
    chore("Add domain notes"),
    chore("Add sitemap notes"),
    cause=Line("links.py", 'words = title.lower().split(" ")'),
)

add(
    "fixture_bug", "tests/test_account.py::test_withdraw",
    start({
        "account.py": '''\
class Account:
    def __init__(self, owner):
        self.owner = owner
        self.balance = 0

    def deposit(self, amount):
        self.balance += amount

    def withdraw(self, amount):
        if amount > self.balance:
            raise ValueError("not enough money")
        self.balance -= amount
''',
        "tests/conftest.py": '''\
import pytest

from account import Account


@pytest.fixture
def account():
    opened = Account("Ada")
    opened.deposit(100)
    return opened
''',
        "tests/test_account.py": '''\
def test_withdraw(account):
    account.withdraw(60)
    assert account.balance == 40
''',
    }),
    chore("Add account rules"),
    chore("Add limits"),
    Commit("Use smaller amounts in fixtures", edits=(
        ("tests/conftest.py", "deposit(100)", "deposit(10)"),), bug=True),
    chore("Add interest notes"),
    cause=Line("tests/conftest.py", "opened.deposit(10)"),
)

add(
    "method_bug", "tests/test_recent.py::test_oldest_is_dropped",
    start({
        "recent.py": '''\
class Recent:
    def __init__(self, size):
        self.size = size
        self.data = {}

    def put(self, key, value):
        self.data[key] = value
        if len(self.data) > self.size:
            oldest = next(iter(self.data))
            del self.data[oldest]

    def keys(self):
        return list(self.data)
''',
        "tests/test_recent.py": '''\
from recent import Recent


def test_oldest_is_dropped():
    recent = Recent(2)
    for key in "abc":
        recent.put(key, key.upper())
    assert recent.keys() == ["b", "c"]
''',
    }),
    chore("Add cache notes"),
    chore("Add size notes"),
    chore("Add eviction notes"),
    chore("Add thread notes"),
    chore("Add speed notes"),
    Commit("Evict from the end", edits=(
        ("recent.py", "next(iter(self.data))", "next(reversed(self.data))"),), bug=True),
    chore("Add usage notes"),
    cause=Line("recent.py", "oldest = next(reversed(self.data))"),
)

add(
    "async_error_swallowed", "tests/test_loader.py::test_bad_id_is_reported",
    start({
        "loader.py": '''\
import asyncio


async def load(user_id):
    await asyncio.sleep(0)
    if user_id < 0:
        raise ValueError("bad id")
    return f"user-{user_id}"


async def load_all(ids):
    jobs = [load(i) for i in ids]
    users = await asyncio.gather(*jobs)
    return list(users)
''',
        "tests/test_loader.py": '''\
import asyncio

import pytest

from loader import load_all


def test_bad_id_is_reported():
    with pytest.raises(ValueError):
        asyncio.run(load_all([1, -2, 3]))
''',
    }),
    chore("Add loader notes"),
    chore("Add timeout notes"),
    Commit("Do not stop at the first error", edits=(
        ("loader.py", "gather(*jobs)", "gather(*jobs, return_exceptions=True)"),), bug=True),
    chore("Add retry notes"),
    chore("Add server notes"),
    cause=Line("loader.py", "users = await asyncio.gather(*jobs, return_exceptions=True)"),
)

add(
    "narrowed_except", "tests/test_age.py::test_missing_age",
    start({
        "age.py": '''\
def parse_age(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def ages(rows):
    return [parse_age(row.get("age")) for row in rows]
''',
        "tests/test_age.py": '''\
from age import ages


def test_missing_age():
    assert ages([{"age": "31"}, {"age": "?"}, {}]) == [31, None, None]
''',
    }),
    chore("Add form notes"),
    chore("Add privacy notes"),
    Commit("Catch only the expected error", edits=(
        ("age.py", "except (TypeError, ValueError):", "except ValueError:"),), bug=True),
    chore("Add field list"),
    cause=Line("age.py", "except ValueError:"),
)

add(
    "late_in_a_loop", "tests/test_years.py::test_leap_years",
    start({
        "years.py": '''\
def is_leap(year):
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def leap_years(first, last):
    count = 0
    for year in range(first, last + 1):
        if is_leap(year):
            count += 1
    return count
''',
        "tests/test_years.py": '''\
from years import leap_years


def test_leap_years():
    assert leap_years(1601, 1850) == 60
''',
    }),
    chore("Add calendar notes"),
    chore("Add history notes"),
    Commit("Simplify the leap year rule", edits=(
        ("years.py", "year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)", "year % 4 == 0"),), bug=True),
    chore("Add date sources"),
    chore("Add date examples"),
    cause=Line("years.py", "return year % 4 == 0"),
)

# --- the cause cannot be observed where it is, or is not a plain edit --------

add(
    "module_constant", "tests/test_tax.py::test_gross",
    start({
        "tax.py": '''\
RATE = 0.2


def gross(net):
    tax = net * RATE
    return net + tax
''',
        "tests/test_tax.py": '''\
from tax import gross


def test_gross():
    assert gross(50) == 60
''',
    }),
    chore("Add tax notes"),
    chore("Add country list"),
    Commit("Update the tax rate", edits=(("tax.py", "RATE = 0.2", "RATE = 0.02"),), bug=True),
    chore("Add filing notes"),
    cause=Line("tax.py", "RATE = 0.02"),
    # Runs at import time, before the test; the first use is here.
    observed=Line("tax.py", "tax = net * RATE"),
)

add(
    "instance_state", "tests/test_loan.py::test_yearly_interest",
    start({
        "loan.py": '''\
class Loan:
    def __init__(self, amount, percent):
        self.amount = amount
        self.rate = percent / 100

    def interest(self, years):
        yearly = self.amount * self.rate
        return yearly * years
''',
        "tests/test_loan.py": '''\
from loan import Loan


def test_yearly_interest():
    loan = Loan(200, 5)
    assert loan.interest(3) == 30
''',
    }),
    chore("Add loan notes"),
    chore("Add bank list"),
    chore("Add rate history"),
    Commit("Store the rate as given", edits=(
        ("loan.py", "self.rate = percent / 100", "self.rate = percent"),), bug=True),
    chore("Add rate examples"),
    cause=Line("loan.py", "self.rate = percent"),
    # Loan has no repr, so its attributes may be invisible until this local.
    observed=Line("loan.py", "yearly = self.amount * self.rate"),
)

add(
    "data_file", "tests/test_menu.py::test_price",
    start({
        "menu.py": '''\
import json
from pathlib import Path


def price(name):
    text = Path(__file__).with_name("menu.json").read_text(encoding="utf-8")
    items = json.loads(text)
    return items[name]
''',
        "menu.json": '{\n  "tea": 3,\n  "cake": 5\n}\n',
        "tests/test_menu.py": '''\
from menu import price


def test_price():
    assert price("cake") == 5
''',
    }),
    chore("Add opening hours"),
    chore("Add allergy notes"),
    Commit("New prices", edits=(("menu.json", '"cake": 5', '"cake": 6'),), bug=True),
    chore("Add table plan"),
    cause=Line("menu.json", '"cake": 6'),
    observed=Line("menu.py", "text = Path(__file__)"),
)

add(
    "deleted_line", "tests/test_login.py::test_spaces_are_ignored",
    start({
        "login.py": '''\
USERS = {"ada": "admin"}


def role(name):
    name = name.strip()
    name = name.lower()
    return USERS.get(name, "guest")
''',
        "tests/test_login.py": '''\
from login import role


def test_spaces_are_ignored():
    assert role(" Ada ") == "admin"
''',
    }),
    chore("Add role list"),
    chore("Add password rules"),
    Commit("Remove redundant cleanup", edits=(("login.py", "    name = name.strip()\n", ""),), bug=True),
    chore("Add guest notes"),
    chore("Add admin notes"),
    removed=Line("login.py", "name = name.strip()"),
)

add(
    "refactor_with_bug", "tests/test_orders.py::test_summary",
    start({
        "orders.py": '''\
def summary(orders):
    total = 0
    for order in orders:
        if order["status"] == "paid":
            total += order["amount"]
    average = total / len(orders)
    return {"total": total, "average": average}
''',
        "tests/test_orders.py": '''\
from orders import summary


def test_summary():
    orders = [
        {"status": "paid", "amount": 30},
        {"status": "open", "amount": 99},
        {"status": "paid", "amount": 60},
    ]
    assert summary(orders) == {"total": 90, "average": 30}
''',
    }),
    chore("Add order states"),
    chore("Add refund notes"),
    Commit("Split the summary into small functions", {"orders.py": '''\
def is_paid(order):
    return order["status"] == "paid"


def paid_orders(orders):
    return [order for order in orders if is_paid(order)]


def summary(orders):
    paid = paid_orders(orders)
    total = sum(order["amount"] for order in paid)
    average = total / len(paid)
    return {"total": total, "average": average}
'''}, bug=True),
    chore("Add report notes"),
    chore("Add export notes"),
    cause=Line("orders.py", "average = total / len(paid)"),
)

add(
    "line_shift", "tests/test_heat.py::test_to_celsius",
    start({
        "heat.py": '''\
def to_celsius(value):
    shifted = value - 32
    return shifted * 5 / 9
''',
        "tests/test_heat.py": '''\
from heat import to_celsius


def test_to_celsius():
    assert to_celsius(212) == 100
''',
    }),
    chore("Add unit notes"),
    Commit("Add a header", edits=(("heat.py", "def to_celsius", '"""Temperatures."""\n\n\ndef to_celsius'),)),
    chore("Add sensor notes"),
    Commit("Add Kelvin and documentation", {"heat.py": '''\
"""Temperatures.

All functions take and return plain numbers.
"""

ZERO = 273.15


def to_kelvin(celsius):
    """Convert Celsius to Kelvin."""
    return celsius + ZERO


def to_celsius(value):
    """Convert Fahrenheit to Celsius."""
    shifted = value + 32
    return shifted * 5 / 9
'''}, bug=True),
    Commit("Add Rankine", edits=(("heat.py", "def to_celsius", '''\
def to_rankine(celsius):
    return to_kelvin(celsius) * 9 / 5


def to_celsius'''),)),
    chore("Add weather notes"),
    cause=Line("heat.py", "shifted = value + 32"),
)

# --- project layouts --------------------------------------------------------

add(
    "src_layout", "tests/unit/test_pricing.py::test_bulk_discount",
    start({
        "pyproject.toml": '[tool.pytest.ini_options]\npythonpath = ["src"]\n',
        "src/shop/__init__.py": "",
        "src/shop/pricing.py": '''\
from .rules import discount


def price(unit, count):
    percent = discount(count)
    return unit * count * (100 - percent) / 100
''',
        "src/shop/rules.py": '''\
def discount(count):
    if count >= 100:
        percent = 20
    elif count >= 10:
        percent = 10
    else:
        percent = 0
    return percent
''',
        "tests/unit/test_pricing.py": '''\
from shop.pricing import price


def test_bulk_discount():
    assert price(2, 10) == 18
''',
    }),
    chore("Add shop notes"),
    Commit("Add a stock module", {"src/shop/stock.py": "def in_stock(count):\n    return count > 0\n"}),
    chore("Add discount table"),
    Commit("Adjust the small discount", edits=(
        ("src/shop/rules.py", "percent = 10", "percent = 5"),), bug=True),
    chore("Add season sale notes"),
    chore("Add coupon notes"),
    cause=Line("src/shop/rules.py", "percent = 5"),
)

add(
    "unicode_paths", "tests/test ölçü.py::test_çevre",
    start({
        "araçlar/__init__.py": "",
        "araçlar/ölçü.py": '''\
def çevre(en, boy):
    toplam = en + boy
    return 2 * toplam
''',
        "tests/test ölçü.py": '''\
from araçlar.ölçü import çevre


def test_çevre():
    assert çevre(3, 4) == 14
''',
    }),
    chore("Add shape notes"),
    chore("Add circle notes"),
    Commit("Çevre hesabını düzelt", edits=(
        ("araçlar/ölçü.py", "toplam = en + boy", "toplam = en * boy"),), bug=True),
    chore("Add square notes"),
    cause=Line("araçlar/ölçü.py", "toplam = en * boy"),
    folder="proje klasörü 測試",
)

# --- difficult histories ----------------------------------------------------

add(
    "test_newer_than_bug", "tests/test_words.py::test_count_ignores_case",
    start({
        "words.py": '''\
def count(text, word):
    found = text.lower().split()
    return found.count(word.lower())
''',
        "tests/test_words.py": '''\
from words import count


def test_count():
    assert count("a b a", "a") == 2
''',
    }),
    chore("Add word notes"),
    chore("Add language notes"),
    Commit("Remove a repeated conversion", edits=(
        ("words.py", "text.lower().split()", "text.split()"),), bug=True),
    chore("Add grammar notes"),
    chore("Add text sources"),
    Commit("Add a test for upper case", edits=(("tests/test_words.py", '"a") == 2\n', '''\
"a") == 2


def test_count_ignores_case():
    assert count("Tea tea TEA", "tea") == 3
'''),)),
    chore("Add reading list"),
    cause=Line("words.py", "found = text.split()"),
)

MILES = {
    "distance.py": '''\
from units import KM_PER_MILE


def to_km(miles):
    km = miles * KM_PER_MILE
    return round(km, 1)
''',
    "units.py": "KM_PER_MILE = 1.609\n",
    "tests/test_distance.py": '''\
from distance import to_km


def test_to_km():
    assert to_km(10) == 16.1
''',
}
RENAME = ("units.py", "KM_PER_MILE", "KM_IN_MILE")
RENAME_BACK = ("units.py", "KM_IN_MILE", "KM_PER_MILE")
MILES_BUG = ("distance.py", "km = miles * KM_PER_MILE", "km = miles / KM_PER_MILE")

add(
    "broken_import_between", "tests/test_distance.py::test_to_km",
    start(MILES),
    chore("Add map notes"),
    Commit("Rename a constant", edits=(RENAME,), broken=True),
    chore("Add route notes", broken=True),
    Commit("Restore the constant", edits=(RENAME_BACK,)),
    chore("Add road notes"),
    Commit("Tidy the conversion", edits=(MILES_BUG,), bug=True),
    chore("Add border notes"),
    cause=Line("distance.py", "km = miles / KM_PER_MILE"),
)

add(
    "broken_import_before_bug", "tests/test_distance.py::test_to_km",
    start(MILES),
    chore("Add map notes"),
    chore("Add route notes"),
    Commit("Rename a constant", edits=(RENAME,), broken=True),
    Commit("Restore the constant and tidy the conversion", edits=(RENAME_BACK, MILES_BUG), bug=True),
    chore("Add road notes"),
    chore("Add border notes"),
    cause=Line("distance.py", "km = miles / KM_PER_MILE"),
)

add(
    "feature_window", "tests/test_textkit.py::test_initials",
    # The feature was added and broken soon after, long before HEAD. Without
    # the feature the test fails too, but that is not the regression.
    Commit("Initial version", {
        "pyproject.toml": PYPROJECT,
        "textkit.py": "def shout(text):\n    return text.upper()\n",
    }, before_feature=True),
    chore("Add text notes", before_feature=True),
    chore("Add style notes", before_feature=True),
    Commit("Add initials", {
        "textkit.py": '''\
def shout(text):
    return text.upper()


def initials(name):
    parts = name.split()
    letters = [part[0] for part in parts]
    return "".join(letters)
''',
        "tests/test_textkit.py": '''\
import textkit


def test_initials():
    assert textkit.initials("Ada King Lovelace") == "AKL"
''',
    }),
    chore("Document initials"),
    Commit("Ignore middle names", edits=(
        ("textkit.py", "for part in parts]", "for part in parts[:2]]"),), bug=True),
    chore("Add name notes"),
    chore("Add title notes"),
    chore("Add spelling notes"),
    chore("Add accent notes"),
    chore("Add release notes"),
    chore("Add support notes"),
    chore("Add thanks"),
    cause=Line("textkit.py", "letters = [part[0] for part in parts[:2]]"),
)

LOOKUP = {
    "reader.py": '''\
def read(line):
    name = line.strip()
    return name
''',
    "phonebook.py": '''\
from reader import read

NUMBERS = {"ada": 11, "can": 22}


def find(line):
    name = read(line)
    return lookup(name)


def lookup(name):
    key = name.strip().lower()
    return NUMBERS.get(key)
''',
    "tests/test_phonebook.py": '''\
from phonebook import find


def test_find():
    assert find("Can ") == 22
''',
}

add(
    "merge_of_two_good_branches", "tests/test_phonebook.py::test_find",
    # Each branch removes one of two redundant strip() calls.
    start(LOOKUP),
    chore("Add phone notes"),
    Commit("lookup() gets clean names already", edits=(
        ("phonebook.py", "name.strip().lower()", "name.lower()"),), branch="cleanup"),
    chore("Add cleanup notes", branch="cleanup"),
    Commit("lookup() strips names itself", edits=(("reader.py", "line.strip()", "line"),)),
    chore("Add area codes"),
    Commit("Merge branch cleanup", merge="cleanup", bug=True),
    chore("Add emergency numbers"),
    chore("Add country codes"),
    # Compared with the first parent, the merge brings in this line.
    cause=Line("phonebook.py", "key = name.lower()"),
)

add(
    "bug_on_merged_branch", "tests/test_phonebook.py::test_find",
    # The merge broke the main line; the commit to name is inside it.
    start(LOOKUP),
    chore("Add phone notes"),
    Commit("Prepare a new directory", {"directory.py": "ENTRIES = []\n"}, branch="numbers"),
    Commit("Correct a number", edits=(("phonebook.py", "return NUMBERS.get(key)", '''\
number = NUMBERS.get(key)
    return number + 1'''),), branch="numbers", bug=True),
    chore("Add area codes"),
    chore("Add directory notes", branch="numbers"),
    Commit("Merge branch numbers", merge="numbers"),
    chore("Add emergency numbers"),
    cause=Line("phonebook.py", "return number + 1"),
)

# --- no culprit exists ------------------------------------------------------

# Real flakiness would make these cases flaky themselves, so the test follows a
# fixed pattern, kept in a file outside the repository.
QUEUE_TEST = '''\
import os
from pathlib import Path

from jobs import first

OUTCOMES = "{pattern}"


def test_first():
    state = Path(os.environ["CORPUS_STATE"])
    run = int(state.read_text()) if state.exists() else 0
    state.write_text(str(run + 1))
    ready = OUTCOMES[run % len(OUTCOMES)] == "P"
    assert first(["a", "b"], ready) == "a"
'''
JOBS = "def first(jobs, ready):\n    return jobs[0] if ready else None\n"

for name, pattern in (("flaky_alternating", "PF"), ("flaky_in_bursts", "FFPP")):
    add(
        name, "tests/test_jobs.py::test_first",
        start({"jobs.py": JOBS, "tests/test_jobs.py": QUEUE_TEST.format(pattern=pattern)}),
        chore("Add queue notes"),
        chore("Add worker notes"),
        chore("Add job list"),
        chore("Add priority notes"),
        chore("Add shutdown notes"),
        status="flaky",
    )

add(
    "always_failing", "tests/test_area.py::test_area",
    start({
        "area.py": "def area(width, height):\n    return width * height\n",
        "tests/test_area.py": '''\
from area import area


def test_area():
    assert area(3, 4) == 13
''',
    }),
    chore("Add area notes"),
    chore("Add room list"),
    Commit("Add volume", {"volume.py": "def volume(a, b, c):\n    return a * b * c\n"}),
    chore("Add floor plan"),
    chore("Add garden notes"),
    status="no_good_commit",
)

add(
    "passes_at_head", "tests/test_greet.py::test_greet",
    start({
        "greet.py": 'def greet(name):\n    return f"Hello {name}"\n',
        "tests/test_greet.py": '''\
from greet import greet


def test_greet():
    assert greet("Ada") == "Hello Ada"
''',
    }),
    chore("Add greeting notes"),
    Commit("Shorten the greeting", edits=(("greet.py", "Hello", "Hi"),)),
    chore("Add tone notes"),
    Commit("Restore the greeting", edits=(("greet.py", "Hi", "Hello"),)),
    chore("Add letter notes"),
    status="not_failing",
)
