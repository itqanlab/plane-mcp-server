"""Plane's production settings plus our URLs. Selected by DJANGO_SETTINGS_MODULE=itqan_ext.settings
on the api container only. Removing that env var rolls the add-on back; no Plane file is edited.

Importing plane.settings.production first runs plane/__init__.py, which starts Celery, which
reads Django settings while this module is still half loaded. Django would then build its
settings from this empty module and fail (no REDIS_SSL). So for the length of the import the
env var names Plane's own module: the nested read loads plane.settings.production the same
way a stock Plane does. Django's outer load then finishes from this module, which by then
holds every Plane setting plus ROOT_URLCONF.
"""

import os

os.environ["DJANGO_SETTINGS_MODULE"] = "plane.settings.production"
from plane.settings.production import *  # noqa: E402,F401,F403

os.environ["DJANGO_SETTINGS_MODULE"] = "itqan_ext.settings"

ROOT_URLCONF = "itqan_ext.root_urls"
