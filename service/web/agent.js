const list = document.querySelector("#bookings");
const count = document.querySelector("#queue-count");
const requestDate = document.querySelector("#request-date");
const notice = document.querySelector("#status");
const confirmation = document.querySelector("#confirmation");
const generate = document.querySelector("#generate");
const usd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const waiverDocumentation = "STORM WAIVER DEN NOV26";
const originalConfirmationPlaceholder = "[original confirmation number]";

let bookings = [];
let expandedId = null;
let selectedId = null;
let showAll = false;
let guardianVerified = false;
const agentNotes = new Map();
let readVersion = 0;
let checking = false;
let generating = false;
let generationQueued = false;
let confirming = false;
let confirmationTimer;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function button(label, action, className) {
  const node = element("button", label, className);
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}

function status(message, isError = false) {
  notice.textContent = message;
  notice.classList.toggle("error", isError);
}

function localTime(value) {
  return value.replace("T", " ").slice(0, 16);
}

async function api(url, options) {
  const response = await fetch(url, { cache: "no-store", ...options });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    const error = new Error(typeof body.detail === "string" ? body.detail : "Request failed (HTTP " + response.status + ").");
    error.status = response.status;
    throw error;
  }
  return response.json();
}

function activeOption(row) {
  const options = row?.suggestion?.options;
  return options?.find(option => option.option_id === selectedId) || options?.[0];
}

function splitFingerprint(row) {
  const option = activeOption(row);
  return option && JSON.stringify([row.suggestion.generated_at, option.flights.map(
    flight => [flight.flight_no, flight.seats, flight.adjacent_seats, flight.includes_lead]
  )]);
}

function toggleBooking(bookingId) {
  expandedId = expandedId === bookingId ? null : bookingId;
  selectedId = null;
  showAll = false;
  guardianVerified = false;
  agentNotes.clear();
  render({ bookingId, control: "review" });
}

function assignment(option, flight) {
  const lead = flight.includes_lead ? ", including the lead passenger" : "";
  if (option.seating_tier === 2) {
    const others = flight.seats - flight.adjacent_seats;
    if (flight.adjacent_seats === 0) {
      return flight.seats + " passengers on this flight, including the lead. No adjacent block is available.";
    }
    const first = flight.adjacent_seats === 1 ? "1 seat for the lead passenger" : flight.adjacent_seats + " seated together" + lead;
    return first + ". " + others + (others === 1 ? " other passenger" : " other passengers") + " on the same flight.";
  }
  const people = flight.seats + (flight.seats === 1 ? " passenger" : " passengers");
  return people + lead + (flight.use_adjacent && flight.seats > 1 ? ", seated together." : ".");
}

function draftBookingNote(row, option) {
  const oldDeparture = row.scheduled_departure ? " departing " + localTime(row.scheduled_departure) : "";
  const lines = [
    "Old flight " + (row.cancelled_flight_no || "[original flight number]") + oldDeparture,
    "Rebooking time (draft, UTC) " + new Date().toISOString(),
    "Waiver used " + (row.waiver_eligible ? "Yes" : "No")
  ];
  if (row.waiver_eligible) lines.push(waiverDocumentation + " " + originalConfirmationPlaceholder);
  for (const flight of option.flights) {
    const otherReferences = option.flights.filter(other => other !== flight)
      .map(other => "[booking number for " + other.flight_no + "]");
    const crossReference = otherReferences.length ? " Other booking(s) " + otherReferences.join(", ") : "";
    lines.push("New flight " + flight.flight_no + " departing " + localTime(flight.departure_datetime) +
      ". " + assignment(option, flight) + crossReference);
  }
  return lines.join("\n");
}

function bookingNoteForConfirmation(row, note) {
  if (!row.waiver_eligible) return note;
  // Confirm supplies the waiver line per flight. Keep an agent-entered reference in the ordinary note.
  return note.split("\n").flatMap(line => {
    const text = line.trim();
    if (text === waiverDocumentation) return [];
    if (!text.startsWith(waiverDocumentation + " ")) return [line];
    const reference = text.slice(waiverDocumentation.length).trim();
    if (reference === originalConfirmationPlaceholder || reference === row.booking_id) return [];
    return ["Original confirmation number " + reference];
  }).join("\n");
}

function renderOption(row, option, index, checked) {
  const card = element("div", null, "option");
  const label = element("label");
  const input = element("input");
  input.type = "radio";
  input.name = "option-" + row.booking_id;
  input.checked = checked;
  input.dataset.control = "option-" + index;
  input.addEventListener("change", () => {
    selectedId = option.option_id;
    guardianVerified = false;
    render({ bookingId: row.booking_id, control: input.dataset.control });
  });
  const tier = ["", "Whole party together", "One flight, split seating", "Separate flights"][option.seating_tier];
  label.append(input, document.createTextNode(tier + (index === 0 ? " · Top suggestion" : "")));
  card.append(label, flightDetails(option));
  return card;
}

function flightDetails(option) {
  const legs = element("ul");
  for (const flight of option.flights) {
    const leg = element("li");
    leg.append(
      element("strong", flight.flight_no + " · " + localTime(flight.departure_datetime)),
      element("div", "Open seats " + flight.open_seats_total + " · Adjacent max " + flight.open_seats_adjacent_max, "metadata"),
      element("div", assignment(option, flight))
    );
    legs.append(leg);
  }
  return legs;
}

function decisionLabel(suggestion) {
  return suggestion.routing === "Revenue Management" ? "Route to Revenue Management" : "Customer decision needed";
}

function guardianMessage(row) {
  let wording = "Customer agreed to split; each child travels with a parent or guardian, 3.5";
  if (row.travels_with_infant) wording += ". This booking includes infant travel. Verify whether the infant requires a seat.";
  return wording;
}

function appendFare(panel, row, option) {
  panel.append(element("h3", "Fare ruling"), element("p", option.fare.summary));
  if (!row.waiver_eligible) {
    panel.append(element("p", "Review refund and fee details under the original fare class (4.1)."));
  }
}

function renderDecision(panel, row) {
  const suggestion = row.suggestion;
  panel.append(
    element("h3", decisionLabel(suggestion) + " · Clause " + suggestion.routing_clause),
    element("p", suggestion.routing_reason)
  );
  if (suggestion.routing === "Revenue Management") {
    panel.append(element("p", "Confirm records the referral to Revenue Management."));
  } else {
    panel.append(element("p", "Confirm records that a customer decision is needed and removes this booking from the queue."));
  }
  for (const flag of suggestion.exceptions) panel.append(element("p", flag));
  const alternatives = suggestion.approval_options;
  if (!alternatives.length) return;

  panel.append(element("h3", "Split seating requires customer approval"), element("p", guardianMessage(row)));
  panel.append(element("p", "Model reason for the first alternative"), element("p", suggestion.model_reason, "metadata"));
  for (const alternative of showAll ? alternatives : alternatives.slice(0, 3)) {
    const card = element("div", null, "option");
    card.append(element("strong", "For discussion only · Customer approval required"), flightDetails(alternative));
    panel.append(card);
  }
  if (alternatives.length > 3) panel.append(showMoreButton(row));
  appendFare(panel, row, alternatives[0]);
}

function showMoreButton(row) {
  const more = button(showAll ? "Show fewer" : "Show more", () => {
    showAll = !showAll;
    if (!showAll && !row.suggestion.options.slice(0, 3).some(candidate => candidate.option_id === selectedId)) {
      selectedId = null;
      guardianVerified = false;
    }
    render({ bookingId: row.booking_id, control: "more" });
  }, "secondary");
  more.dataset.control = "more";
  more.setAttribute("aria-expanded", String(showAll));
  return more;
}

function renderDetails(row, option) {
  const panel = element("div", null, "details");
  panel.id = "details-" + row.booking_id;
  const suggestion = row.suggestion;
  if (!suggestion) {
    const message = row.message || (row.state === "pending" ? "Generate suggestions to review this booking." : "Refreshing this booking’s suggestion against current inventory.");
    panel.append(element("p", message, row.state === "error" ? "error" : null));
    return panel;
  }
  panel.append(element("p", "Waiver eligible " + (row.waiver_eligible ? "Yes" : "No") +
    " · Original fare " + row.fare_class + " · Fare paid " + usd.format(row.fare_paid_usd)));
  if (!option) {
    renderDecision(panel, row);
    return panel;
  }
  panel.append(element("p", "Model reason for the top suggestion"));
  panel.append(element("p", suggestion.model_reason, "metadata"));

  const fieldset = element("fieldset", null, "option-list");
  fieldset.append(element("legend", "Rebooking options"));
  const visible = showAll ? suggestion.options : suggestion.options.slice(0, 3);
  visible.forEach((candidate, index) => fieldset.append(renderOption(row, candidate, index, candidate.option_id === option.option_id)));
  panel.append(fieldset);
  if (suggestion.options.length > 3) panel.append(showMoreButton(row));

  appendFare(panel, row, option);
  if (option.seating_tier > 1) {
    const flag = element("label", null, "guardian");
    const checkbox = element("input");
    checkbox.type = "checkbox";
    checkbox.checked = guardianVerified;
    checkbox.addEventListener("change", () => {
      guardianVerified = checkbox.checked;
      panel.closest(".booking").querySelector('[data-control="confirm"]').disabled = confirming || !guardianVerified;
    });
    flag.append(checkbox, document.createTextNode(guardianMessage(row)));
    panel.append(flag);
  }
  const note = element("label", "Agent note (optional)", "note");
  const input = element("textarea");
  input.maxLength = 4000;
  const noteKey = row.suggestion.generated_at + "/" + option.option_id;
  if (!agentNotes.has(noteKey)) agentNotes.set(noteKey, draftBookingNote(row, option));
  input.value = agentNotes.get(noteKey);
  input.dataset.control = "note";
  input.addEventListener("input", () => { agentNotes.set(noteKey, input.value); });
  note.append(input);
  panel.append(note);
  return panel;
}

function renderRow(row) {
  const card = element("li", null, "booking");
  card.dataset.bookingId = row.booking_id;
  const open = expandedId === row.booking_id;
  const option = open ? activeOption(row) : row.suggestion?.options[0];
  const summary = element("div", null, "summary");
  const identity = element("div");
  identity.append(element("h2", row.booking_id), element("p", row.lead_passenger_name || "Lead passenger unavailable"));
  const itinerary = element("div");
  itinerary.append(
    element("strong", row.origin_airport + " → " + row.destination_airport + " · Party of " + row.party_size),
    element("p", "Earliest " + localTime(row.earliest_acceptable_departure))
  );
  const suggested = element("div");
  if (row.suggestion) {
    const top = row.suggestion.options[0];
    suggested.append(
      element("span", row.suggestion.status, "tag " + row.suggestion.status),
      element("p", top ? top.flights.map(flight => flight.flight_no).join(" + ") : decisionLabel(row.suggestion))
    );
  } else {
    const state = { pending: "Awaiting suggestion", refreshing: "Refreshing…", error: "Suggestion unavailable" };
    suggested.append(element("p", row.message || state[row.state], row.state === "error" ? "error" : null));
  }

  const actions = element("div", null, "actions");
  const review = button(open ? "Close" : "Review", () => toggleBooking(row.booking_id), "secondary");
  review.dataset.control = "review";
  review.setAttribute("aria-expanded", String(open));
  review.setAttribute("aria-label", (open ? "Close " : "Review ") + row.booking_id);
  if (open) review.setAttribute("aria-controls", "details-" + row.booking_id);
  const confirm = button("Confirm", () => confirmRow(row, option, open));
  confirm.dataset.control = "confirm";
  confirm.setAttribute("aria-label", "Confirm " + row.booking_id);
  confirm.disabled = confirming || !row.suggestion || (option?.seating_tier > 1 && (!open || !guardianVerified));
  actions.append(review, confirm);
  if (row.state === "error" && !notice.dataset.loadError) {
    const retry = button("Retry", () => startGeneration(row.booking_id), "secondary");
    retry.dataset.control = "retry";
    retry.setAttribute("aria-label", "Retry suggestion for " + row.booking_id);
    retry.disabled = generating || confirming;
    actions.append(retry);
  }
  summary.append(identity, itinerary, suggested, actions);
  card.append(summary);
  if (open) card.append(renderDetails(row, option));
  return card;
}

function render(focus) {
  const previouslyFocused = document.activeElement;
  const parent = previouslyFocused?.closest(".booking");
  const preserve = focus || (parent && { bookingId: parent.dataset.bookingId, control: previouslyFocused.dataset.control });
  list.replaceChildren(...bookings.map(renderRow));
  count.textContent = bookings.length + (bookings.length === 1 ? " booking" : " bookings") + " · Newest cancellations first";
  const hasFailures = bookings.some(row => row.state === "error") && !notice.dataset.loadError;
  generate.textContent = hasFailures ? "Retry failed suggestions" : "Generate suggestions";
  generate.disabled = generating || confirming || (!hasFailures && !bookings.some(row => row.state === "pending"));
  if (preserve?.control) {
    const card = [...list.children].find(node => node.dataset.bookingId === preserve.bookingId);
    card?.querySelector('[data-control="' + preserve.control + '"]')?.focus();
  }
}

async function loadQueue(initial = false) {
  const version = ++readVersion;
  checking = true;
  try {
    const result = await api("/api/waiting-bookings");
    if (version !== readVersion) return;
    requestDate.textContent = "Request date " + result.request_date;
    const recovered = notice.dataset.loadError;
    delete notice.dataset.loadError;
    const changed = initial || JSON.stringify(bookings) !== JSON.stringify(result.bookings);
    if (changed) {
      const before = splitFingerprint(bookings.find(row => row.booking_id === expandedId));
      bookings = result.bookings;
      const open = bookings.find(row => row.booking_id === expandedId);
      if (!open) expandedId = null;
      if (before !== splitFingerprint(open)) guardianVerified = false;
      render();
    }
    if (!bookings.length) {
      generationQueued = false;
      status("No bookings are waiting for rebooking.");
    } else if (generationQueued) {
      const remaining = bookings.filter(row => row.state === "refreshing").length;
      const failures = bookings.filter(row => row.state === "error").length;
      if (remaining) {
        status("Generating suggestions. Bookings remaining " + remaining + ".");
      } else {
        generationQueued = false;
        if (failures) {
          status("Suggestions unavailable for " + failures + " bookings. Retry failed suggestions.", true);
        } else {
          const remainingToGenerate = bookings.some(row => row.state === "pending");
          status(remainingToGenerate ? "Select Generate suggestions for the remaining bookings." : "Suggestions are ready.");
        }
      }
    } else if (initial || recovered) {
      status("");
    }
  } catch (error) {
    if (version !== readVersion) return;
    notice.dataset.loadError = "true";
    status("Could not load current bookings. " + error.message + " Retrying automatically.", true);
    bookings = bookings.map(row => ({ ...row, suggestion: undefined, state: "error", message: error.message }));
    render();
  } finally {
    if (version === readVersion) checking = false;
  }
}

function showConfirmation(bookingId, record) {
  clearTimeout(confirmationTimer);
  const outcomes = {
    revenue_management: "Routing to Revenue Management recorded",
    customer_decision_needed: "Customer decision needed"
  };
  confirmation.replaceChildren(
    element("strong", bookingId + " · " + (outcomes[record.outcome_type] || "Confirmation recorded")),
    element("p", record.booking_note || record.reason)
  );
  confirmation.hidden = false;
  confirmationTimer = setTimeout(() => { confirmation.hidden = true; }, 20000);
}

async function confirmRow(row, option, open) {
  confirming = true;
  readVersion++;
  render();
  try {
    const record = await api("/api/waiting-bookings/" + encodeURIComponent(row.booking_id) + "/confirm", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        generated_at: row.suggestion.generated_at,
        option_id: option?.option_id || null,
        customer_split_consent: option?.seating_tier > 1 && open && guardianVerified,
        agent_note: open && option ? bookingNoteForConfirmation(
          row, agentNotes.get(row.suggestion.generated_at + "/" + option.option_id) || ""
        ) : ""
      })
    });
    const affected = new Set((record.flights || []).map(flight => flight.flight_no));
    bookings = bookings.filter(item => item.booking_id !== row.booking_id).map(item => {
      if (!item.suggestion || !affected.size) return item;
      const options = item.suggestion.options.concat(item.suggestion.approval_options);
      const affectedOption = options.some(candidate => candidate.flights.some(flight => affected.has(flight.flight_no)));
      return affectedOption ? { ...item, suggestion: undefined, state: "refreshing" } : item;
    });
    if (expandedId === row.booking_id) expandedId = null;
    status("");
    showConfirmation(row.booking_id, record);
  } catch (error) {
    status(error.message, error.status !== 409);
    if (error.status === 409) {
      bookings = bookings.map(item => item.booking_id === row.booking_id
        ? { ...item, suggestion: undefined, state: "refreshing" }
        : item);
      guardianVerified = false;
    }
  } finally {
    confirming = false;
    render();
    await loadQueue();
  }
}

async function startGeneration(bookingId) {
  const failedOnly = bookings.some(row => row.state === "error");
  generating = true;
  render();
  status(bookingId ? "Retrying suggestion for " + bookingId + "…" : "Starting suggestion generation…");
  try {
    const path = bookingId
      ? "/api/waiting-bookings/" + encodeURIComponent(bookingId) + "/retry"
      : "/api/suggestions/generate" + (failedOnly ? "?failed_only=true" : "");
    const result = await api(path, { method: "POST" });
    generationQueued = result.queued > 0 || generationQueued;
    if (result.queued && bookingId) {
      status("Retrying suggestion for " + bookingId + "…");
    } else {
      status(result.queued ? "Generating suggestions for " + result.queued + " bookings." : "No bookings queued.");
    }
  } catch (error) {
    status("Could not start generation. " + error.message, true);
  } finally {
    generating = false;
    await loadQueue();
    render();
  }
}

generate.addEventListener("click", () => startGeneration());
loadQueue(true);
setInterval(() => { if (!checking && !confirming && !generating) loadQueue(); }, 4000);
