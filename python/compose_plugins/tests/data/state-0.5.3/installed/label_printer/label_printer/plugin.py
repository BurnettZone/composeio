"""A plug-in of contract 0.5: it answers each job with the number of labels."""
from typing import ClassVar

from pydantic import BaseModel

from composebus.plugin import ComposePlugin

JOB, PRINTED = "plugins/label_printer/job", "plugins/label_printer/printed"


class LabelPrinter(ComposePlugin):
    class Config(BaseModel):
        copies: int = 1

    name = "label_printer"
    version = "1.0.0"
    publishes = [PRINTED]
    subscribes = [JOB]
    bus_types: ClassVar[dict] = {PRINTED: "EVENT", JOB: "EVENT"}

    def start(self, bus):
        self._bus = bus
        bus.subscribe_events(JOB, self._print)

    def _print(self, namespace, event_type, data):
        self._bus.publish_event(PRINTED, "printed", {"labels": data["n"] * self.config.copies})
