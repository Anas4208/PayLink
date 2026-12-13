"""Notifications: what the customer is told, and through which channel.

The brief's Notifications module: SMS, email and push with retry and templates
(section 3.1). This is the first slice of it, the part hard case 2 needs: one
template, one channel interface, and the rule that a failed message never
changes a payment. Retry and the undelivered state come with case 5.
"""

from src.notifications.channels import Channel, LoggingChannel, RecordingChannel
from src.notifications.models import Message, NotificationError, Template
from src.notifications.service import Notifier, default_notifier, payment_processing

__all__ = [
    "Channel",
    "LoggingChannel",
    "Message",
    "NotificationError",
    "Notifier",
    "RecordingChannel",
    "Template",
    "default_notifier",
    "payment_processing",
]
