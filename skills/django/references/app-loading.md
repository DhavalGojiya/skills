# How Django Finds and Loads Apps

What `INSTALLED_APPS` accepts, how Django turns each string into an `AppConfig`, when your `ready()` runs, and what `name` and `label` do. It covers the three ways to write an entry, apps one folder down (such as `dashboard/offers/`), and every failure, loud or silent.

Verified against Django [5.2.20](https://github.com/django/django/tree/5.2.20) LTS source (`apps/config.py`, `apps/registry.py`, `utils/module_loading.py`) and by running `scripts/check_app_loading.py` on Python 3.14 with Django 5.2.20 and 6.1.2, which printed identical results for all 32 cases. `apps/config.py` is byte-identical in the two releases. Every "Source:" link points at the commit the `5.2.20` tag names, with line numbers.

______________________________________________________________________

## Table of Contents

01. [Words Used Here](#1-words-used-here)
02. [The Three Ways to Write an Entry](#2-the-three-ways-to-write-an-entry)
03. [`AppConfig.create()` Step by Step](#3-appconfigcreate-step-by-step)
04. [The Same Code for Each of the Three Entries](#4-the-same-code-for-each-of-the-three-entries)
05. [What Happens After `create()`](#5-what-happens-after-create)
06. [Choosing Between Several Classes](#6-choosing-between-several-classes)
07. [`ready()`](#7-ready)
08. [`name` and `label`](#8-name-and-label)
09. [An App One Folder Down](#9-an-app-one-folder-down)
10. [All Measured Cases](#10-all-measured-cases)
11. [Quick Reference](#11-quick-reference)

______________________________________________________________________

## 1. Words Used Here

| Word         | Meaning                                                      |
| ------------ | ------------------------------------------------------------ |
| Package      | A folder Python can import, such as `shop/`                  |
| Module       | A single `.py` file, such as `shop/apps.py`                  |
| Entry        | One string in `INSTALLED_APPS`                               |
| Config class | A subclass of `AppConfig`                                    |
| Plain config | `AppConfig` itself, used when Django picks no class of yours |

The examples use this app:

```text
project/              <- on sys.path (manage.py lives here)
├── manage.py
└── shop/
    ├── __init__.py
    └── apps.py
```

```python
from django.apps import AppConfig


class ShopConfig(AppConfig):
    name = "shop"

    def ready(self):
        ...
```

______________________________________________________________________

## 2. The Three Ways to Write an Entry

| Entry                    | What it points at | Class Django uses                     | `name`      | `label` | Your `ready()`   |
| ------------------------ | ----------------- | ------------------------------------- | ----------- | ------- | ---------------- |
| `"shop"`                 | the package       | `ShopConfig`, found in `shop/apps.py` | `shop`      | `shop`  | runs             |
| `"shop.apps.ShopConfig"` | the class         | `ShopConfig`                          | `shop`      | `shop`  | runs             |
| `"shop.apps"`            | the module        | plain `AppConfig`                     | `shop.apps` | `apps`  | **does not run** |

The third one is a mistake that raises nothing at load time. Use one of the first two.

______________________________________________________________________

## 3. `AppConfig.create()` Step by Step

`create()` gets one entry and returns one config object. `cls` is `AppConfig` itself. It starts with three empty variables:

Source: [`django/apps/config.py#L105-L107`](https://github.com/django/django/blob/54df3f09f88092c5de84791051dbb421fce5443c/django/apps/config.py#L105-L107)

```python
app_config_class = None
app_name = None
app_module = None
```

| Variable           | Holds                                |
| ------------------ | ------------------------------------ |
| `app_config_class` | which class to build                 |
| `app_name`         | the import path of the app's package |
| `app_module`       | the imported module                  |

### Step 1: try the entry as a package or module

Source: [`django/apps/config.py#L110-L113`](https://github.com/django/django/blob/54df3f09f88092c5de84791051dbb421fce5443c/django/apps/config.py#L110-L113)

```python
try:
    app_module = import_module(entry)
except Exception:
    pass
```

The error is thrown away on purpose: a class path is not importable as a module, and that is not a mistake yet. If the import works, the `else:` block runs.

### Step 2: look for an `apps` submodule

Source: [`django/apps/config.py#L121-L123`](https://github.com/django/django/blob/54df3f09f88092c5de84791051dbb421fce5443c/django/apps/config.py#L121-L123)

```python
if module_has_submodule(app_module, APPS_MODULE_NAME):
    mod_path = "%s.%s" % (entry, APPS_MODULE_NAME)
    mod = import_module(mod_path)
```

Only a package can have a submodule. A package has `__path__`; a single file does not:

Source: [`django/utils/module_loading.py#L74-L81`](https://github.com/django/django/blob/54df3f09f88092c5de84791051dbb421fce5443c/django/utils/module_loading.py#L74-L81)

```python
def module_has_submodule(package, module_name):
    """See if 'module' is in 'package'."""
    try:
        package_name = package.__name__
        package_path = package.__path__
    except AttributeError:
        # package isn't a package.
        return False
```

So `"shop"` goes on to search `shop/apps.py`, and `"shop.apps"` gets `False` here. Django never looks for config classes inside the module you named.

### Step 3: pick a class from `apps.py`

Source: [`django/apps/config.py#L126-L136`](https://github.com/django/django/blob/54df3f09f88092c5de84791051dbb421fce5443c/django/apps/config.py#L126-L136)

```python
app_configs = [
    (name, candidate)
    for name, candidate in inspect.getmembers(mod, inspect.isclass)
    if (
        issubclass(candidate, cls)
        and candidate is not cls
        and getattr(candidate, "default", True)
    )
]
if len(app_configs) == 1:
    app_config_class = app_configs[0][1]
```

A class counts when it is a subclass of `AppConfig`, is not `AppConfig` itself, and does not say `default = False`. `inspect.getmembers` lists **every** class the module can see, including ones it imported.

With more than one candidate, only `default = True` decides:

Source: [`django/apps/config.py#L140-L152`](https://github.com/django/django/blob/54df3f09f88092c5de84791051dbb421fce5443c/django/apps/config.py#L140-L152)

```python
app_configs = [
    (name, candidate)
    for name, candidate in app_configs
    if getattr(candidate, "default", False)
]
if len(app_configs) > 1:
    candidates = [repr(name) for name, _ in app_configs]
    raise RuntimeError(
        "%r declares more than one default AppConfig: "
        "%s." % (mod_path, ", ".join(candidates))
    )
elif len(app_configs) == 1:
    app_config_class = app_configs[0][1]
```

### Step 4: fall back to the plain config

Source: [`django/apps/config.py#L155-L157`](https://github.com/django/django/blob/54df3f09f88092c5de84791051dbb421fce5443c/django/apps/config.py#L155-L157)

```python
if app_config_class is None:
    app_config_class = cls
    app_name = entry
```

This line is inside the `else:` of step 1, so it only happens when the entry was importable. It is why a missed class is silent.

### Step 5: try the entry as a class path

Source: [`django/apps/config.py#L160-L164`](https://github.com/django/django/blob/54df3f09f88092c5de84791051dbb421fce5443c/django/apps/config.py#L160-L164)

```python
if app_config_class is None:
    try:
        app_config_class = import_string(entry)
    except Exception:
        pass
```

`import_string` cuts at the **last** dot, imports the left side as a module and reads the right side from it:

Source: [`django/utils/module_loading.py#L24-L30`](https://github.com/django/django/blob/54df3f09f88092c5de84791051dbb421fce5443c/django/utils/module_loading.py#L24-L30)

```python
try:
    module_path, class_name = dotted_path.rsplit(".", 1)
except ValueError as err:
    raise ImportError("%s doesn't look like a module path" % dotted_path) from err

try:
    return cached_import(module_path, class_name)
```

That is why `"shop.apps.ShopConfig.ShopConfig"` fails: it asks for a module called `shop.apps.ShopConfig`.

### Step 6: both failed, so raise

Source: [`django/apps/config.py#L167-L193`](https://github.com/django/django/blob/54df3f09f88092c5de84791051dbb421fce5443c/django/apps/config.py#L167-L193)

```python
if app_module is None and app_config_class is None:
    # If the last component of entry starts with an uppercase letter,
    # then it was likely intended to be an app config class; if not,
    # an app module. Provide a nice error message in both cases.
    mod_path, _, cls_name = entry.rpartition(".")
    if mod_path and cls_name[0].isupper():
        # We could simply re-trigger the string import exception, but
        # we're going the extra mile and providing a better error
        # message for typos in INSTALLED_APPS.
        # This may raise ImportError, which is the best exception
        # possible if the module at mod_path cannot be imported.
        mod = import_module(mod_path)
        candidates = [
            repr(name)
            for name, candidate in inspect.getmembers(mod, inspect.isclass)
            if issubclass(candidate, cls) and candidate is not cls
        ]
        msg = "Module '%s' does not contain a '%s' class." % (
            mod_path,
            cls_name,
        )
        if candidates:
            msg += " Choices are: %s." % ", ".join(candidates)
        raise ImportError(msg)
    else:
        # Re-trigger the module import exception.
        import_module(entry)
```

Reaching line 167 with both values empty always ends in an error. The code only chooses the message. A capital letter after the last dot means you probably meant a class, so it lists the classes it found. Otherwise line 193 runs the import from step 1 again, this time with nothing catching the error.

### Step 7: check, then build

Source: [`django/apps/config.py#L197-L222`](https://github.com/django/django/blob/54df3f09f88092c5de84791051dbb421fce5443c/django/apps/config.py#L197-L222)

```python
if not issubclass(app_config_class, AppConfig):
    raise ImproperlyConfigured("'%s' isn't a subclass of AppConfig." % entry)

# Obtain app name here rather than in AppClass.__init__ to keep
# all error checking for entries in INSTALLED_APPS in one place.
if app_name is None:
    try:
        app_name = app_config_class.name
    except AttributeError:
        raise ImproperlyConfigured("'%s' must supply a name attribute." % entry)

# Ensure app_name points to a valid module.
try:
    app_module = import_module(app_name)
except ImportError:
    raise ImproperlyConfigured(
        "Cannot import '%s'. Check that '%s.%s.name' is correct."
        % (
            app_name,
            app_config_class.__module__,
            app_config_class.__qualname__,
        )
    )

# Entry is a path to an app config class.
return app_config_class(app_name, app_module)
```

`app_name` is still `None` when a class was found (steps 3 and 5), so it is read from the class at line 204. It is never cut out of the entry string. Line 210 then imports it.

`__init__` fills in whatever the class did not set:

Source: [`django/apps/config.py#L33-L47`](https://github.com/django/django/blob/54df3f09f88092c5de84791051dbb421fce5443c/django/apps/config.py#L33-L47)

```python
if not hasattr(self, "label"):
    self.label = app_name.rpartition(".")[2]
if not self.label.isidentifier():
    raise ImproperlyConfigured(
        "The app label '%s' is not a valid Python identifier." % self.label
    )

# Human-readable name for the application e.g. "Admin".
if not hasattr(self, "verbose_name"):
    self.verbose_name = self.label.title()

# Filesystem path to the application directory e.g.
# '/path/to/django/contrib/admin'.
if not hasattr(self, "path"):
    self.path = self._path_from_module(app_module)
```

______________________________________________________________________

## 4. The Same Code for Each of the Three Entries

| Lines                         | `"shop"`                  | `"shop.apps.ShopConfig"`  | `"shop.apps"`                 |
| ----------------------------- | ------------------------- | ------------------------- | ----------------------------- |
| 111, import the entry         | works                     | fails, ignored            | works                         |
| 121, has an `apps` submodule? | yes                       | skipped                   | **no**, it is a file          |
| 126-152, pick a class         | `ShopConfig`              | skipped                   | skipped                       |
| 155-157, plain fallback       | not needed                | skipped                   | plain `AppConfig`             |
| 162, `import_string`          | not needed                | `ShopConfig`              | not needed                    |
| 204, `app_name`               | `ShopConfig.name`         | `ShopConfig.name`         | the entry, set at 157         |
| 222, result                   | `ShopConfig("shop", ...)` | `ShopConfig("shop", ...)` | `AppConfig("shop.apps", ...)` |

______________________________________________________________________

## 5. What Happens After `create()`

The registry calls `create()` for every entry, then loads in three phases.

Source: [`django/apps/registry.py#L87-L110`](https://github.com/django/django/blob/54df3f09f88092c5de84791051dbb421fce5443c/django/apps/registry.py#L87-L110)

```python
for entry in installed_apps:
    if isinstance(entry, AppConfig):
        app_config = entry
    else:
        app_config = AppConfig.create(entry)
    if app_config.label in self.app_configs:
        raise ImproperlyConfigured(
            "Application labels aren't unique, "
            "duplicates: %s" % app_config.label
        )

    self.app_configs[app_config.label] = app_config
    app_config.apps = self

# Check for duplicate app names.
counts = Counter(
    app_config.name for app_config in self.app_configs.values()
)
duplicates = [name for name, count in counts.most_common() if count > 1]
if duplicates:
    raise ImproperlyConfigured(
        "Application names aren't unique, "
        "duplicates: %s" % ", ".join(duplicates)
    )
```

Both the `label` and the `name` of every app must be unique.

Source: [`django/apps/registry.py#L114-L124`](https://github.com/django/django/blob/54df3f09f88092c5de84791051dbb421fce5443c/django/apps/registry.py#L114-L124)

```python
# Phase 2: import models modules.
for app_config in self.app_configs.values():
    app_config.import_models()

self.clear_cache()

self.models_ready = True

# Phase 3: run ready() methods of app configs.
for app_config in self.get_app_configs():
    app_config.ready()
```

| Phase | Does                                           | You can use         |
| ----- | ---------------------------------------------- | ------------------- |
| 1     | imports each app package and builds its config | nothing from models |
| 2     | imports each app's `models`                    | models              |
| 3     | calls every `ready()`                          | everything          |

### What goes wrong with `"shop.apps"`

The app's name is now `shop.apps`, so Django looks for `shop.apps.models`, `shop.apps.migrations` and `shop.apps.templatetags`, which do not exist. A model in `shop/models.py` belongs to no installed app:

Source: [`django/db/models/base.py#L133-L140`](https://github.com/django/django/blob/54df3f09f88092c5de84791051dbb421fce5443c/django/db/models/base.py#L133-L140)

```python
if getattr(meta, "app_label", None) is None:
    if app_config is None:
        if not abstract:
            raise RuntimeError(
                "Model class %s.%s doesn't declare an explicit "
                "app_label and isn't in an application in "
                "INSTALLED_APPS." % (module, name)
            )
```

```text
RuntimeError: Model class shop.models.Deal doesn't declare an explicit app_label and isn't in an application in INSTALLED_APPS.
```

The app's folder is still `shop/`, so templates and static files can keep working and hide the mistake. A second entry ending in `.apps` fails with `Application labels aren't unique, duplicates: apps`.

______________________________________________________________________

## 6. Choosing Between Several Classes

This table is for the package entry `"shop"`.

| `shop/apps.py` contains                    | Result                                                                    |
| ------------------------------------------ | ------------------------------------------------------------------------- |
| no file at all                             | plain `AppConfig`                                                         |
| one config class                           | that class                                                                |
| two classes, one with `default = True`     | that one                                                                  |
| two classes, neither with `default = True` | plain `AppConfig`, **no error**                                           |
| two classes, both with `default = True`    | `RuntimeError: 'shop.apps' declares more than one default AppConfig: ...` |
| one class with `default = False`           | plain `AppConfig`, **no error**                                           |
| one class, plus an imported base class     | plain `AppConfig`, **no error**                                           |

The full class path always uses the class it names, whatever `default` says.

### The imported base class

```python
from django.apps import AppConfig

from common.apps import BaseConfig  # a second AppConfig subclass in this module


class ShopConfig(BaseConfig):
    name = "shop"
```

`BaseConfig` and `ShopConfig` both count, neither sets `default = True`, so `"shop"` gets the plain config and `ShopConfig.ready()` never runs. Set `default = True` on `ShopConfig`, or import the module instead (`from common import apps as common_apps`).

### `default_app_config` does nothing

Before Django 3.2 a package entry found your class only through `default_app_config` in `__init__.py`. Django 4.1 removed it, and the line is now an unused variable.

______________________________________________________________________

## 7. `ready()`

`ready()` runs for **every** installed app, however its entry is written (line 124 above). The plain config has an empty one. So the question is never "which entry style calls `ready()`", only "did Django pick my class".

Put start-up work there, such as connecting signals. A library may depend on it: django-haystack creates its signal processor in `ready()`, so without its config class, real-time index updates stop with no error.

______________________________________________________________________

## 8. `name` and `label`

|                | `name`                                           | `label`                                                    |
| -------------- | ------------------------------------------------ | ---------------------------------------------------------- |
| What it is     | the import path of the package                   | a short id for the app                                     |
| Default        | required on a config class                       | last part of `name`                                        |
| Used for       | importing `models`, `migrations`, `templatetags` | table names, migration records, `"label.Model"` references |
| Must be unique | yes                                              | yes                                                        |

Table names are built from the label:

Source: [`django/db/models/options.py#L234-L236`](https://github.com/django/django/blob/54df3f09f88092c5de84791051dbb421fce5443c/django/db/models/options.py#L234-L236)

```python
# If the db_table wasn't provided, use the app_label + model_name.
if not self.db_table:
    self.db_table = "%s_%s" % (self.app_label, self.model_name)
```

Applied migrations are recorded by label too:

Source: [`django/db/migrations/recorder.py#L99-L102`](https://github.com/django/django/blob/54df3f09f88092c5de84791051dbb421fce5443c/django/db/migrations/recorder.py#L99-L102)

```python
def record_applied(self, app, name):
    """Record that a migration was applied."""
    self.ensure_schema()
    self.migration_qs.create(app=app, name=name)
```

So changing the label of an app that has models changes the table names Django expects and makes its migrations look unapplied. Moving the folder and keeping the label does neither; only `name` and the import paths change.

URL namespaces are separate: `app_name` in `urls.py` does not come from the label, even when the two are spelled the same.

______________________________________________________________________

## 9. An App One Folder Down

A project with two apps that end in the same word:

```text
project/
├── manage.py
├── offers/                  # the models
│   ├── __init__.py
│   └── apps.py
└── dashboard/               # a folder that groups apps
    ├── __init__.py
    └── offers/              # screens for managing offers
        ├── __init__.py
        └── apps.py
```

```python
# offers/apps.py
class OffersConfig(AppConfig):
    name = "offers"


# dashboard/offers/apps.py
class DashboardOffersConfig(AppConfig):
    name = "dashboard.offers"
    label = "dashboard_offers"
```

```python
INSTALLED_APPS = [
    "offers",
    "dashboard.offers",  # or "dashboard.offers.apps.DashboardOffersConfig"
]
```

### Why `name` is dotted

Line 210 passes `name` straight to `import_module()`, and imports are resolved from `sys.path`, not from the folder of the file. `"dashboard.offers"` imports `dashboard/__init__.py` and then `dashboard/offers/__init__.py`.

### Why the label is set

Without it the label is the last part of `name`, `offers`, which is taken:

```text
ImproperlyConfigured: Application labels aren't unique, duplicates: offers
```

### What a short `name` does

With `name = "offers"` in `dashboard/offers/apps.py`:

| Top-level `offers`              | Result                                                                                              |
| ------------------------------- | --------------------------------------------------------------------------------------------------- |
| does not exist                  | `Cannot import 'offers'. Check that 'dashboard.offers.apps.DashboardOffersConfig.name' is correct.` |
| exists and is installed         | `Application names aren't unique, duplicates: offers`                                               |
| exists and is **not** installed | **no error**: the config now stands for the top-level `offers` folder                               |

### Table names

A model `Deal` in `dashboard/offers/models.py` gets the table `dashboard_offers_deal` with the label set, and `offers_deal` without it.

______________________________________________________________________

## 10. All Measured Cases

Run `uv run scripts/check_app_loading.py` to reproduce this table. Add `--with django==<version>` to try another release.

| #   | Case                                       | Entry                                                       | Result                                                                                |
| --- | ------------------------------------------ | ----------------------------------------------------------- | ------------------------------------------------------------------------------------- |
| 1   | no `apps.py`                               | `"shop"`                                                    | plain `AppConfig`                                                                     |
| 2   | one class                                  | `"shop"`                                                    | `ShopConfig`                                                                          |
| 3   | full class path                            | `"shop.apps.ShopConfig"`                                    | `ShopConfig`                                                                          |
| 4   | path stops at `apps`                       | `"shop.apps"`                                               | plain `AppConfig`, label `apps`                                                       |
| 5   | two classes, one `default=True`            | `"shop"`                                                    | the default one                                                                       |
| 6   | two classes, no default                    | `"shop"`                                                    | plain `AppConfig`                                                                     |
| 7   | two classes, full path to one              | `"shop.apps.FullConfig"`                                    | `FullConfig`                                                                          |
| 8   | two classes, both default                  | `"shop"`                                                    | `RuntimeError`                                                                        |
| 9   | only class has `default=False`             | `"shop"`                                                    | plain `AppConfig`                                                                     |
| 10  | `default=False`, full path                 | `"shop.apps.ShopConfig"`                                    | `ShopConfig`                                                                          |
| 11  | imported base class                        | `"shop"`                                                    | plain `AppConfig`                                                                     |
| 12  | `default_app_config` set                   | `"shop"`                                                    | ignored, plain `AppConfig`                                                            |
| 13  | class name twice                           | `"shop.apps.ShopConfig.ShopConfig"`                         | `No module named 'shop.apps.ShopConfig'; 'shop.apps' is not a package`                |
| 14  | typo in class name                         | `"shop.apps.ShopConfg"`                                     | `Module 'shop.apps' does not contain a 'ShopConfg' class. Choices are: 'ShopConfig'.` |
| 15  | typo in package name                       | `"shpo"`                                                    | `No module named 'shpo'`                                                              |
| 16  | class is not an `AppConfig`                | `"shop.apps.Helper"`                                        | `'shop.apps.Helper' isn't a subclass of AppConfig.`                                   |
| 17  | class has no `name`                        | `"shop.apps.ShopConfig"`                                    | `'shop.apps.ShopConfig' must supply a name attribute.`                                |
| 18  | wrong `name`                               | `"shop.apps.ShopConfig"`                                    | `Cannot import 'shp'. Check that 'shop.apps.ShopConfig.name' is correct.`             |
| 19  | broken import in `apps.py`                 | `"shop"`                                                    | that `ModuleNotFoundError`                                                            |
| 20  | broken import in `apps.py`                 | `"shop.apps.ShopConfig"`                                    | that `ModuleNotFoundError`                                                            |
| 21  | folder without `__init__.py`               | `"shop"`                                                    | `ShopConfig`                                                                          |
| 22  | same app listed both ways                  | `"shop"`, `"shop.apps.ShopConfig"`                          | `Application labels aren't unique, duplicates: shop`                                  |
| 23  | two entries ending in `.apps`              | `"shop.apps"`, `"blog.apps"`                                | `Application labels aren't unique, duplicates: apps`                                  |
| 24  | model, path stops at `apps`                | `"shop.apps"`                                               | `RuntimeError` when the model is imported                                             |
| 25  | nested, full path                          | `"offers"`, `"dashboard.offers.apps.DashboardOffersConfig"` | both load                                                                             |
| 26  | nested, package path                       | `"offers"`, `"dashboard.offers"`                            | both load                                                                             |
| 27  | nested, no label                           | `"offers"`, nested class path                               | `Application labels aren't unique, duplicates: offers`                                |
| 28  | nested, short `name`                       | nested class path                                           | `Cannot import 'offers'. ...`                                                         |
| 29  | short `name`, other `offers` not installed | nested class path                                           | loads the wrong folder, no error                                                      |
| 30  | short `name`, other `offers` installed     | `"offers"`, nested class path                               | `Application names aren't unique, duplicates: offers`                                 |
| 31  | table name with label                      | nested class path                                           | `dashboard_offers_deal`                                                               |
| 32  | table name without label                   | nested class path                                           | `offers_deal`                                                                         |

______________________________________________________________________

## 11. Quick Reference

```text
INSTALLED_APPS entry
  │
  ├─ importable as a package or module?
  │     ├─ package with apps.py
  │     │     one candidate class ............ use it
  │     │     several, one default=True ...... use that one
  │     │     several default=True ........... RuntimeError
  │     │     none chosen .................... plain AppConfig
  │     └─ no apps.py, or a single file ...... plain AppConfig
  │
  ├─ importable as a class? ................... use it
  │
  └─ neither .................................. error
```

| Want                           | Do                                                      |
| ------------------------------ | ------------------------------------------------------- |
| A normal app                   | `"shop"`, one config class in `apps.py`                 |
| To pick one of several classes | the full class path, or `default = True`                |
| An app inside a folder         | dotted `name`, plus a `label` if the last part is taken |
| To know which class loaded     | `type(apps.get_app_config("shop"))`                     |
