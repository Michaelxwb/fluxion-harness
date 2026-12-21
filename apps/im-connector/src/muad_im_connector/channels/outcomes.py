"""Delivery outcomes that a channel can prove or must leave unresolved."""

from muad_im_gateway.channels.base import ChannelAdapterUnavailable


class ChannelNotReady(ChannelAdapterUnavailable):
    """发送前连接尚未就绪；调用方应保留命令并重试，不能写成终态失败。"""


class SendRejected(ChannelAdapterUnavailable):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"channel rejected delivery ({code})")


class SendFenced(ChannelAdapterUnavailable):
    """Bot lease lost before the channel send; nothing user-visible was sent."""


class SendOutcomeUnknown(ChannelAdapterUnavailable):
    """The channel may have accepted the message before the failure."""
