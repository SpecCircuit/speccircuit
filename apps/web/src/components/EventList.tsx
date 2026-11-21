import { Badge, Button } from "@mildford/ui";
import { useState } from "react";
import type { RunEvent } from "../api/schemas";
import { EmptyState } from "./ApiState";

const GROUP_THRESHOLD = 3;

function formatTime(value?: string) {
  if (!value) return "Time unavailable";
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? value : date.toLocaleString();
}

function eventName(event: RunEvent) {
  return event.type ?? event.event_type ?? "event";
}

function EventRowBody({ event }: { event: RunEvent }) {
  const payload = event.data ?? event.payload;
  return (
    <>
      <time>{formatTime(event.created_at ?? event.timestamp)}</time>
      <strong>{eventName(event)}</strong>
      {event.message && <p>{event.message}</p>}
      {payload && <pre>{JSON.stringify(payload, null, 2)}</pre>}
    </>
  );
}

type EventGroup = { name: string; events: RunEvent[] };

function groupConsecutive(events: RunEvent[]): EventGroup[] {
  const groups: EventGroup[] = [];
  for (const event of events) {
    const name = eventName(event);
    const previous = groups[groups.length - 1];
    if (previous && previous.name === name) previous.events.push(event);
    else groups.push({ name, events: [event] });
  }
  return groups;
}

function EventGroupItem({ group }: { group: EventGroup }) {
  const [open, setOpen] = useState(false);
  const count = group.events.length;
  const first = group.events[0];
  const last = group.events[count - 1];
  const firstTime = formatTime(first.created_at ?? first.timestamp);
  const lastTime = formatTime(last.created_at ?? last.timestamp);
  return (
    <li className="events__group">
      <Button
        aria-expanded={open}
        className="events__group-toggle"
        fullWidth
        onClick={() => setOpen((value) => !value)}
        type="button"
        variant="ghost"
      >
        <span className="events__group-caret" aria-hidden="true">
          {open ? "▾" : "▸"}
        </span>
        <strong>{group.name}</strong>
        <Badge tone="success">{count}×</Badge>
        <time className="events__group-range">
          {firstTime === lastTime ? firstTime : `${firstTime} – ${lastTime}`}
        </time>
      </Button>
      {open && (
        <div className="events__group-body">
          <div className="events__group-rows">
            {group.events.map((event) => (
              <div className="events__row" key={event.seq}>
                <EventRowBody event={event} />
              </div>
            ))}
          </div>
          <Button
            className="events__group-sticky"
            onClick={() => setOpen(false)}
            size="small"
            type="button"
            variant="secondary"
          >
            Collapse ▴
          </Button>
        </div>
      )}
    </li>
  );
}

export function EventList({ events }: { events: RunEvent[] }) {
  if (!events.length) return <EmptyState>No events have been recorded.</EmptyState>;

  const groups = groupConsecutive(events);

  return (
    <ol className="events">
      {groups.map((group) =>
        group.events.length >= GROUP_THRESHOLD ? (
          <EventGroupItem key={`group-${group.events[0].seq}`} group={group} />
        ) : (
          group.events.map((event) => (
            <li className="events__row" key={event.seq}>
              <EventRowBody event={event} />
            </li>
          ))
        ),
      )}
    </ol>
  );
}
