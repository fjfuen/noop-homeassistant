"""Constants for the NOOP integration."""

DOMAIN = "noop"
API_PATH = "/api/noop_push"
CONF_TOKEN = "token"
STORAGE_KEY = "noop_receiver"
STORAGE_VERSION = 1
SIGNAL_DATA_UPDATED = f"{DOMAIN}_data_updated"
COMPUTED_SUFFIX = "-noop"
ALARM_PATH = f"{API_PATH}/alarm"
ALARM_STORAGE_KEY = "noop_alarm"
SIGNAL_ALARM_UPDATED = f"{DOMAIN}_alarm_updated"
