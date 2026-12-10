"""Delivery outcomes that a channel can prove or must leave unresolved."""

from muad_im_gateway.channels.base import ChannelAdapterUnavailable


class SendRejected(ChannelAdapterUnavailable):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"channel rejected delivery ({code})")


class SendOutcomeUnknown(ChannelAdapterUnavailable):
    """The channel may have accepted the message before the failure."""
