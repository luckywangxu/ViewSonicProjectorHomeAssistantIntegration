"""Constants for the viewsonic_projector integration."""

from .viewsonic_projector_tcp import InputSource

DOMAIN = "viewsonic_projector"

# Source values are fixed by the protocol (see InputSource):
# HDMI 1 = 0x03, HDMI 2 = 0x07, USB-C = 0x0F.
PROJECTOR_MODELS: dict[str, dict[InputSource, str]] = {
    "PX701-4K Pro": {
        InputSource.HDMI_1: "HDMI 1",
        InputSource.HDMI_2: "HDMI 2",
    },
    "PX748-4K": {
        InputSource.HDMI_1: "HDMI 1",
        InputSource.HDMI_2: "HDMI 2",
        InputSource.USB_C: "USB-C",
    },
}

PROJECTOR_MODELS_LIST = list(PROJECTOR_MODELS)
