const form = document.querySelector("#search");
const statusLine = document.querySelector("#status");
const results = document.querySelector("#results");
const labels = ["", "Together on one flight", "Split seating on one flight", "Split across flights"];
const localTime = value => value.replace("T", " ").slice(0, 16);
const dollars = value => `$${Number(value).toFixed(2)}`;
const today = new Date();
form.elements.request_date.value = new Date(today - today.getTimezoneOffset() * 60000).toISOString().slice(0, 10);

function add(parent, tag, value, className) {
  const child = document.createElement(tag);
  if (value) child.textContent = value;
  if (className) child.className = className;
  parent.append(child);
  return child;
}

function list(parent, values) {
  if (!values?.length) return;
  const items = add(parent, "ul");
  values.forEach(value => add(items, "li", value));
}

async function send(url, body) {
  const response = await fetch(url, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body),
  });
  const data = await response.json();
  if (!response.ok && !data.refreshed) {
    throw new Error(typeof data.detail === "string" ? data.detail : "Check the request details and try again.");
  }
  return data;
}

function render(data, url, request) {
  results.replaceChildren();
  add(results, "h2", data.booking_id);
  if (data.confirmed_rebooking) {
    add(results, "h3", "Rebooking confirmed");
    add(results, "pre", data.confirmed_rebooking.booking_note);
    return;
  }
  const booking = data.booking;
  if (booking) {
    add(results, "p", `${booking.origin_airport} → ${booking.destination_airport} · ${booking.party_size} travelers · Original flight ${booking.cancelled_flight_no}`);
    add(results, "p", `${booking.fare_class} · ${dollars(booking.fare_paid_usd)} paid · ${booking.waiver_eligible ? "Waiver eligible" : "Original fare rules apply"}`);
    add(results, "p", `Earliest departure ${localTime(booking.earliest_acceptable_departure)} local`);
    if (booking.agent_note) add(results, "p", `Agent note · ${booking.agent_note}`, "callout");
  }
  list(results, data.exceptions);
  if (data.model_note_flags?.length) {
    add(results, "h3", "Additional note flags for review");
    list(results, data.model_note_flags);
  }
  if (!data.options.length) {
    add(results, "p", data.reason);
    add(results, "strong", `Route to ${data.routing === "Agent" ? "the agent" : data.routing}`);
    return;
  }
  add(results, "h3", `${data.options.length} ranked flight options`);
  const cards = add(results, "div", "", "cards");
  const hiddenCards = [];
  data.options.forEach((option, index) => {
    const card = add(cards, "article", "", "card");
    if (index >= 3) {
      card.hidden = true;
      hiddenCards.push(card);
    }
    const heading = add(card, "div", "", "option-heading");
    add(heading, "h4", `${option.flights.map(flight => flight.flight_no).join(" + ")} · ${labels[option.seating_tier]}`);
    add(heading, "span", option.weather_risk_flag ? "Weather risk" : "No weather risk", option.weather_risk_flag ? "risk" : "clear");
    for (const flight of option.flights) {
      add(card, "p", `${flight.flight_no} · ${localTime(flight.departure_datetime)} → ${localTime(flight.arrival_datetime)} local · ${flight.flight_status}`);
      add(card, "p", `${flight.open_seats_total} open · Largest adjacent block ${flight.open_seats_adjacent_max} · ${flight.fare_class_open}`);
      if (option.flights.length > 1) add(card, "p", flight.weather_risk_flag ? "Weather risk on this flight" : "No weather risk on this flight");
    }
    add(card, "p", option.proposed_seating);
    add(card, "p", option.fare.summary);
    if (option.fare.fare_difference_usd) add(card, "p", `Fare difference ${dollars(option.fare.fare_difference_usd)}`);
    add(card, "p", option.fare.fee_rule);
    if (option.fare.refund_rule) add(card, "p", option.fare.refund_rule);
    if (option.fare.assumption) add(card, "p", option.fare.assumption);
    if (option.explanation) add(card, "p", option.explanation, "explanation");
    list(card, option.exceptions);
    const details = add(card, "details");
    add(details, "summary", "Review booking note");
    const newFlights = option.flights.map(flight => flight.flight_no).join(", ");
    add(details, "p", `Old flight ${booking.cancelled_flight_no} · New flight(s) ${newFlights}. Confirmation time is recorded when you confirm.`);
    if (booking.waiver_eligible) add(details, "p", `STORM WAIVER DEN NOV26 ${data.booking_id} · Added to each flight record`);
    else add(details, "p", "Original fare rules apply.");
    const noteLabel = add(details, "label", "Additional booking note");
    const note = add(noteLabel, "textarea");
    note.maxLength = 4000;
    const button = add(card, "button", "Confirm");
    button.addEventListener("click", async () => {
      setBusy(true, "Confirming rebooking…");
      try {
        const response = await send(`${url}/confirm`, {
          ...request, option_id: option.option_id, agent_note: note.value,
        });
        if (response.refreshed) {
          render(response.refreshed, url, request);
          statusLine.textContent = response.detail;
        } else {
          render({booking_id: data.booking_id, confirmed_rebooking: response}, url, request);
          statusLine.textContent = "Rebooking confirmed.";
        }
      } catch (error) {
        statusLine.textContent = error.message;
      } finally {
        setBusy(false);
      }
    });
  });
  if (hiddenCards.length) {
    const more = add(results, "button", `Show more (${hiddenCards.length})`, "secondary");
    more.setAttribute("aria-expanded", "false");
    more.addEventListener("click", () => {
      const expanded = more.getAttribute("aria-expanded") === "true";
      hiddenCards.forEach(card => { card.hidden = expanded; });
      more.setAttribute("aria-expanded", String(!expanded));
      more.textContent = expanded ? `Show more (${hiddenCards.length})` : "Show fewer";
    });
  }
}

function setBusy(busy, message) {
  document.querySelectorAll("button").forEach(button => { button.disabled = busy; });
  if (message) statusLine.textContent = message;
}

form.addEventListener("submit", async event => {
  event.preventDefault();
  const values = new FormData(form);
  const booking = values.get("booking").trim().toUpperCase();
  const url = `/api/bookings/${encodeURIComponent(booking)}`;
  const request = {request_date: values.get("request_date"), split_consent: values.has("split_consent")};
  for (const key of ["origin_airport", "destination_airport", "requested_departure_date"]) {
    const value = values.get(key).trim().toUpperCase();
    if (value) request[key] = value;
  }
  const groups = values.get("groups").trim();
  if (groups) request.verified_group_sizes = groups.split(",").map(Number);
  results.replaceChildren();
  setBusy(true, "Checking flight inventory…");
  try {
    render(await send(`${url}/options`, request), url, request);
    statusLine.textContent = "";
  } catch (error) {
    statusLine.textContent = error.message;
  } finally {
    setBusy(false);
  }
});
