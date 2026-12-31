# /// script
# requires-python = ">=3.14"
# dependencies = ["django==5.2.20"]
# ///
"""Load small throwaway projects and report what Django makes of each
INSTALLED_APPS entry.

Each case writes its own files to a temporary directory and runs django.setup()
in a new interpreter, then prints every app's config class, name, label and
folder, and whether a ready() written in the project ran. Add
`--with django==6.1.2` to `uv run` to test another version.
"""

import subprocess
import sys
import tempfile
from pathlib import Path

import django

RUNNER = """
import sys
from importlib import import_module
from pathlib import Path

import django
from django.conf import settings

apps_list, then_import = eval(sys.argv[1]), eval(sys.argv[2])
try:
    settings.configure(INSTALLED_APPS=apps_list)
    django.setup()
    from django.apps import apps

    for config in apps.get_app_configs():
        folder = Path(config.path).relative_to(Path.cwd())
        print(
            f"  {type(config).__name__} name={config.name} "
            f"label={config.label} folder={folder}"
        )
    for module in then_import:
        for value in vars(import_module(module)).values():
            if isinstance(value, type) and value.__module__ == module:
                print(f"  {value.__name__} db_table={value._meta.db_table}")
except Exception as error:
    print(f"  {type(error).__name__}: {error}")
"""


def config(
    class_name="ShopConfig", name="shop", label=None, default=None, base="AppConfig"
):
    lines = [f"class {class_name}({base}):"]
    if name:
        lines.append(f'    name = "{name}"')
    if label:
        lines.append(f'    label = "{label}"')
    if default is not None:
        lines.append(f"    default = {default}")
    lines += [
        "",
        "    def ready(self):",
        f'        print("  ready() ran: {class_name}")',
    ]
    return "\n".join(lines) + "\n\n\n"


def apps_py(*classes, imports=""):
    return "from django.apps import AppConfig\n" + imports + "\n\n" + "".join(classes)


def app(path, apps_source=None, init=""):
    files = {f"{path}/__init__.py": init}
    if apps_source:
        files[f"{path}/apps.py"] = apps_source
    return files


MODEL = """from django.db import models


class Deal(models.Model):
    title = models.CharField(max_length=50)
"""

ONE = app("shop", apps_py(config()))
TWO_NO_DEFAULT = app("shop", apps_py(config("BasicConfig"), config("FullConfig")))
BROKEN = app("shop", apps_py(config(), imports="import not_installed\n"))
TOP_OFFERS = app("offers", apps_py(config("OffersConfig", "offers")))


def nested(name="dashboard.offers", label="dashboard_offers"):
    return app("dashboard") | app(
        "dashboard/offers", apps_py(config("DashboardOffersConfig", name, label))
    )


FULL = "shop.apps.ShopConfig"
NESTED_FULL = "dashboard.offers.apps.DashboardOffersConfig"

# (case, files, INSTALLED_APPS, modules to import after setup)
CASES = [
    ("package, no apps.py", app("shop"), ["shop"]),
    ("package, one class", ONE, ["shop"]),
    ("full class path", ONE, [FULL]),
    ("path stops at apps", ONE, ["shop.apps"]),
    (
        "two classes, one default=True",
        app("shop", apps_py(config("BasicConfig"), config("FullConfig", default=True))),
        ["shop"],
    ),
    ("two classes, no default", TWO_NO_DEFAULT, ["shop"]),
    ("two classes, full path to one", TWO_NO_DEFAULT, ["shop.apps.FullConfig"]),
    (
        "two classes, both default=True",
        app(
            "shop",
            apps_py(
                config("BasicConfig", default=True), config("FullConfig", default=True)
            ),
        ),
        ["shop"],
    ),
    (
        "only class has default=False",
        app("shop", apps_py(config(default=False))),
        ["shop"],
    ),
    (
        "default=False, full path",
        app("shop", apps_py(config(default=False))),
        [FULL],
    ),
    (
        "apps.py imports a shared base class",
        app("common")
        | {
            "common/apps.py": apps_py("class BaseConfig(AppConfig):\n    pass\n"),
        }
        | app(
            "shop",
            apps_py(
                config(base="BaseConfig"),
                imports="from common.apps import BaseConfig\n",
            ),
        ),
        ["shop"],
    ),
    (
        "default_app_config in __init__.py",
        app(
            "shop",
            apps_py(config("BasicConfig"), config("FullConfig")),
            init='default_app_config = "shop.apps.FullConfig"\n',
        ),
        ["shop"],
    ),
    ("class name written twice", ONE, [FULL + ".ShopConfig"]),
    ("typo in class name", ONE, ["shop.apps.ShopConfg"]),
    ("typo in package name", ONE, ["shpo"]),
    (
        "class is not an AppConfig",
        app("shop", apps_py(config(), "class Helper:\n    pass\n")),
        ["shop.apps.Helper"],
    ),
    ("class has no name", app("shop", apps_py(config(name=None))), [FULL]),
    ("class has a wrong name", app("shop", apps_py(config(name="shp"))), [FULL]),
    ("broken import in apps.py, package", BROKEN, ["shop"]),
    ("broken import in apps.py, full path", BROKEN, [FULL]),
    ("folder without __init__.py", {"shop/apps.py": apps_py(config())}, ["shop"]),
    ("same app listed both ways", ONE, ["shop", FULL]),
    (
        "two paths that stop at apps",
        ONE | app("blog", apps_py(config("BlogConfig", "blog"))),
        ["shop.apps", "blog.apps"],
    ),
    (
        "model, path stops at apps",
        ONE | {"shop/models.py": MODEL},
        ["shop.apps"],
        ["shop.models"],
    ),
    (
        "nested: full path, own label",
        TOP_OFFERS | nested(),
        ["offers", NESTED_FULL],
    ),
    (
        "nested: package path, own label",
        TOP_OFFERS | nested(),
        ["offers", "dashboard.offers"],
    ),
    (
        "nested: no label, clashes with offers",
        TOP_OFFERS | nested(label=None),
        ["offers", NESTED_FULL],
    ),
    ("nested: short name", nested(name="offers"), [NESTED_FULL]),
    (
        "nested: short name, other offers not installed",
        TOP_OFFERS | nested(name="offers"),
        [NESTED_FULL],
    ),
    (
        "nested: short name, other offers installed",
        TOP_OFFERS | nested(name="offers"),
        ["offers", NESTED_FULL],
    ),
    (
        "nested: table name with label",
        nested() | {"dashboard/offers/models.py": MODEL},
        [NESTED_FULL],
        ["dashboard.offers.models"],
    ),
    (
        "nested: table name without label",
        nested(label=None) | {"dashboard/offers/models.py": MODEL},
        [NESTED_FULL],
        ["dashboard.offers.models"],
    ),
]


def main():
    print(f"Django {django.__version__}", flush=True)
    for number, (title, files, installed, *then) in enumerate(CASES, 1):
        with tempfile.TemporaryDirectory() as root:
            for path, source in files.items():
                target = Path(root, path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(source)
            print(f"\n{number}. {title}: {installed}", flush=True)
            modules = then[0] if then else []
            # -c puts the working directory, the temporary project, on sys.path.
            subprocess.run(
                [sys.executable, "-c", RUNNER, repr(installed), repr(modules)],
                cwd=root,
                check=True,
            )


if __name__ == "__main__":
    main()
