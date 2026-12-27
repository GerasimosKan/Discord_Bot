"use strict";

const HOUR = 3600000;
const FIRST_HOUR = 6;  // a day in the timetable ends at six in the morning, so a late evening stays in one piece
const LOST = "No connection to the bot. Trying again.";
const UNSURE = "No answer from the bot, so it may or may not have worked. Look in Discord before you try again.";
const LAST = {7: "7 days", 30: "30 days", 365: "365 days"};

const $ = id => document.getElementById(id);
const all = selector => [...document.querySelectorAll(selector)];
const slots = all(".slot");  // row by row, seven in each

let server = null;  // id of the server on the page
let state = null;
let timer, quiet;
let changes = 0;  // counts changes, to recognise a state that was read before one
let busy = false;
let draft = null;  // the server whose window for an event was open when the login ended
let usually;  // function: people in voice on average at a weekday and hour
let best = null;  // start of the best hour of the coming days
let editing = null;  // the event in the window, null for a new one
let lasts = 2 * HOUR;  // how long the event in the window lasts
let sort = {by: "voice", down: true};
const kept = new Map();  // address of statistics -> {at, data}
const names = new Map();  // event id -> {count, text}, the opened lists of interested people
const edited = new Set();  // ids of the settings that are changed but not saved
const shown = new Map();  // element -> the data it was last built from

/** Texts from people only ever become text, never HTML */
function make(tag, more, ...inside) {
    const element = Object.assign(document.createElement(tag), more);
    element.append(...inside);
    return element;
}

/** Build the inside again only when the data is new, and keep the focus where it was */
function fill(element, data, build) {
    const key = JSON.stringify(data);
    if (shown.get(element) === key) return;
    shown.set(element, key);
    const focus = element.contains(document.activeElement) && document.activeElement.id;
    element.replaceChildren(...build());
    if (focus) ($(focus) || $("new-event")).focus({preventScroll: true});
}

function write(element, text) {
    if (element.textContent !== text) element.textContent = text;
}

/** Fill a select. A channel that is chosen but not in the list stays chosen */
function choose(select, options, value) {
    if (!options.some(([id]) => id === value)) options = [...options, [value, "A channel that is not in this list"]];
    fill(select, options, () => options.map(([id, name]) => new Option(name, id)));
    select.value = value;
}
const channels = list => list.map(({id, name}) => [id, name]);

/* Dates and numbers, in the person's own time zone */

function format(options) {
    const formatter = new Intl.DateTimeFormat("en-GB", options);
    return moment => formatter.format(moment);
}
const clock = format({hour: "2-digit", minute: "2-digit"});
const weekday = format({weekday: "long"});
const shortDay = format({weekday: "short"});
const day = format({weekday: "short", day: "numeric", month: "short"});
const date = format({day: "numeric", month: "short", year: "numeric"});
const plural = (number, one, many = `${one}s`) => `${number.toLocaleString("en-GB")} ${number === 1 ? one : many}`;
const duration = minutes => minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60).toLocaleString("en-GB")} h ${minutes % 60} min`;
const midnight = (moment, days = 0) => new Date(moment.getFullYear(), moment.getMonth(), moment.getDate() + days);
const relative = new Intl.RelativeTimeFormat("en-GB", {numeric: "auto"});
const ago = hour => relative.format(Math.round((midnight(new Date(hour * HOUR)) - midnight(new Date())) / HOUR / 24), "day");
/** As an input of the type datetime-local wants it: 2026-12-31T21:00 */
const local = moment => new Date(moment - new Date(moment).getTimezoneOffset() * 60000).toISOString().slice(0, 16);

function roundUp(number, steps) {
    const ten = 10 ** Math.floor(Math.log10(number));
    return ten * [...steps, 10].find(step => step * ten >= number);
}

function when({start, end, running}) {
    const from = new Date(start), to = new Date(end);
    const text = `${day(from)}, ${clock(from)}`;
    if (!end) return running ? `Since ${text}` : text;
    return `${text} to ${to - from < 24 * HOUR ? "" : `${day(to)}, `}${clock(to)}`;
}

/* Talking to the bot */

/** Status 0: no answer, or one that is not from the bot, like the error page of a proxy */
async function api(path, body) {
    try {
        const response = await fetch(path, {
            ...(body && {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)}),
            signal: AbortSignal.timeout(body ? 70000 : 20000),  // the bot answers a change within 60 seconds
        });
        return {data: await response.json(), status: response.status, ok: response.ok};
    } catch {
        return {data: {}, status: 0, ok: false};
    }
}

function say(text, problem = false) {
    clearTimeout(quiet);
    write($("answer"), text);
    $("answer").classList.toggle("problem", problem);
    if (!problem && !busy) quiet = setTimeout(say, 8000, "");
}

/** Ask for a change, one at a time. True when the bot did it */
async function change(path, body) {
    if (busy) return false;
    const asked = server;
    changes++;
    const focus = document.activeElement;
    document.body.classList.toggle("busy", busy = $("views").inert = $("event-form").inert = true);
    write($("event-answer"), "");
    say("Working on it…");
    const {ok, status, data} = await api(`/api/servers/${server}/${path}`, body);
    changes++;
    document.body.classList.toggle("busy", busy = $("views").inert = $("event-form").inert = false);
    // The list may have been built again meanwhile
    if (document.activeElement === document.body) ($(focus.id) || focus).focus({preventScroll: true});
    const answer = status ? data.message : UNSURE;
    const inWindow = !ok && $("event").open;
    say(inWindow ? "" : answer, !ok);
    if (inWindow && status !== 401) write($("event-answer"), answer);
    if (status === 401) showLogin(answer);
    if (ok && asked === server) show(data.server);
    return ok;
}

/** Statistics are read again after five minutes. When that fails, the old ones stay on the page */
async function statistics(address) {
    const old = kept.get(address);
    if (old && Date.now() - old.at < HOUR / 12) return old.data;
    const {ok, status, data} = await api(address);
    if (status === 401) showLogin(data.message);
    if (ok) kept.set(address, {at: Date.now(), data});
    return ok ? data : old?.data;
}

async function poll() {
    if (document.hidden || !server) return;  // before a server is open, start() has the timer
    clearTimeout(timer);
    const asked = server, before = changes;
    const {ok, status, data} = await api(`/api/servers/${server}`);
    if (asked !== server) return;
    if (status === 401) return showLogin(data.message);
    clearTimeout(timer);
    timer = setTimeout(status === 404 ? start : poll, ok ? 10000 : 5000);
    write($("lost"), ok ? "" : status ? data.message : LOST);
    if (ok && (before === changes || !state)) show(data);
}

/* Login and servers */

function showLogin(why = "") {
    clearTimeout(timer);
    if ($("event").open) draft = server;
    server = state = null;
    // What was sent last may have worked, and its text is still there to send again
    if ($("answer").textContent !== UNSURE) say("");
    for (const window of all("dialog[open]")) window.close();
    $("app").hidden = true;
    $("login").hidden = false;
    write($("login-answer"), why);
    $("password").focus();
}

async function login() {
    $("login-form").inert = true;
    write($("login-answer"), "");
    const {ok, status, data} = await api("/login", {password: $("password").value});
    $("login-form").inert = false;
    if (!ok) return showLogin(status ? data.message : "No connection to the bot. Try again in a moment.");
    $("password").value = "";
    start();
}

async function start() {
    clearTimeout(timer);
    $("login").hidden = true;
    $("app").hidden = false;
    const {ok, status, data} = await api("/api/servers");
    if (status === 401) return showLogin(data.message);
    const found = ok && data.length > 0;
    write($("lost"), found ? "" : ok ? "The bot is not in a server yet. Invite it in Discord, then it appears here by itself." : status ? data.message : LOST);
    if (!found) {
        $("views").hidden = $("server").hidden = true;
        timer = setTimeout(start, 5000);
        return;
    }
    const last = draft || localStorage.getItem("server");
    $("server").replaceChildren(...data.map(({id, name}) => new Option(name, id)));
    $("server").value = data.some(({id}) => id === last) ? last : data[0].id;
    $("server").hidden = data.length < 2;
    $("server-name").hidden = data.length > 1;
    write($("server-name"), data[0].name);
    openServer($("server").value);
}

function openServer(id) {
    localStorage.setItem("server", id);
    server = id;
    state = null;
    names.clear();
    edited.clear();
    $("views").hidden = true;
    for (const old of ["active", "found"]) write($(old), "");
    for (const old of ["charts", "rows"]) fill($(old), "", () => []);
    poll();
}

/* The four parts */

const part = () => ["members", "post", "settings"].find(name => location.hash === `#${name}`) || "plan";
const range = () => document.querySelector("[name=days]:checked").value;
const address = () => `/api/servers/${server}/stats?days=${part() === "plan" ? 30 : range()}`;

function show(data) {
    state = data;
    $("views").hidden = false;
    draw();
    if (draft === server) $("event").showModal();
    draft = null;
}

async function draw() {
    const now = part();
    for (const link of all("nav a")) link.ariaCurrent = link.hash === `#${now}` ? "page" : null;
    for (const section of all("#views > section")) section.hidden = section.id !== `${now}-view`;
    if (!state) return;
    if (now === "post") return drawPost();
    if (now === "settings") return drawSettings();
    if (now === "plan") drawPlan();
    else $("members-view").classList.add("reading");
    const wanted = address(), data = await statistics(wanted);
    if (!state || wanted !== address()) return;
    if (data) $("members-view").classList.remove("reading");
    if (!data) write($(now === "plan" ? "scale" : "counting"), "The numbers could not be read. Trying again.");
    else if (now === "plan") drawPlan();
    else drawMembers(data);
}

/* Plan */

const slotOf = moment => moment.getDay() * 24 + moment.getHours();

/** People in voice on average, to one decimal. undefined: this hour of this weekday did not come by since the counting began */
function averages({since, hours}) {
    const minutes = {}, times = {};
    const now = Math.floor(Date.now() / HOUR);  // not over yet, so it does not count
    const first = Math.max(since ?? now, now - 30 * 24);
    for (let hour = first; hour < now; hour++) {
        const slot = slotOf(new Date(hour * HOUR));
        times[slot] = (times[slot] || 0) + 1;
    }
    for (const [hour, , voice] of hours) {
        const slot = slotOf(new Date(hour * HOUR));
        if (hour >= first && hour < now) minutes[slot] = (minutes[slot] || 0) + voice;
    }
    return moment => {
        const slot = slotOf(moment);
        return times[slot] && Math.round((minutes[slot] || 0) / 6 / times[slot]) / 10;
    };
}

function drawPlan() {
    const now = new Date(), first = midnight(new Date(now - FIRST_HOUR * HOUR));
    const numbers = kept.get(address())?.data;
    usually = numbers ? averages(numbers) : () => undefined;
    drawWeek(now, first, numbers?.since);
    drawSlips(now, first);
    write($("zone"), `Times are in your time zone, ${Intl.DateTimeFormat().resolvedOptions().timeZone}. The rows after 23 are the night to the next day.`);
    $("no-events").hidden = state.may.events;
    $("new-event").disabled = !state.may.events;
    fill($("voice"), state.in_voice, () => state.in_voice.length
        ? state.in_voice.map(({channel, people}) => make("p", {}, make("b", {}, channel), make("br"), people.join(", ")))
        : [make("p", {className: "soft"}, "Nobody at the moment.")]);
    fill($("events"), [state.events, state.voice_channels, state.may.events, [...names]], () => state.events.length
        ? state.events.map(drawEvent)
        : [make("li", {className: "soft"}, `Nothing is planned.${state.may.events ? " Press a time in the timetable to make the first event." : ""}`)]);
}

function drawWeek(now, first, since) {
    const times = slots.map((slot, index) => {
        const hour = FIRST_HOUR + Math.floor(index / 7);
        const time = new Date(first.getFullYear(), first.getMonth(), first.getDate() + index % 7, hour);
        // The clocks go forward: this hour does not exist
        const missing = time.getHours() !== hour % 24;
        return {slot, time, missing, over: missing || time - now <= -HOUR, people: usually(time)};
    });
    const top = Math.max(...times.map(({people}) => people || 0));
    const step = top && roundUp(top / 4, [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8]);
    const bestSlot = top && times.reduce((a, b) => b.over || (b.people || 0) <= (a?.people || 0) ? a : b, null);
    best = bestSlot ? bestSlot.time : null;
    for (const one of times) {
        const {slot, time, missing, over, people} = one;
        const level = people === undefined ? "unknown" : Math.min(4, Math.ceil(people / step || 0));
        slot.className = `slot tip-on level-${level}${over ? " over" : ""}${one === bestSlot ? " best" : ""}`;
        slot.value = Number(time);
        slot.ariaDisabled = over || !state.may.events;
        slot.ariaLabel = missing ? "The clocks go forward\nThis hour does not exist"
            : `${people === undefined ? "Not counted yet" : people ? `${plural(people, "person", "people")} in voice on average` : "Usually nobody in voice"}\n${day(time)}, ${clock(time)}`;
        write(slot, time.getHours() || missing ? "" : shortDay(time));
    }
    [...$("days").cells].slice(1).forEach((cell, column) => {
        const {time} = times[column];
        fill(cell, Number(time), () => [make("span", {}, shortDay(time)), make("b", {}, String(time.getDate()))]);
    });
    const night = best && best.getHours() < FIRST_HOUR;
    write($("best"), best ? `Most people are around on ${weekday(midnight(best, night ? -1 : 0))}${night ? " night" : ""} at ${clock(best)}` : "The coming seven days");
    fill($("scale"), [String(since), step], () => {
        if (!step) {
            return [since === undefined ? "Reading when people are around…"
                : `${since === null ? "Nothing is counted yet." : `Counting since ${date(since * HOUR)}.`} `
                + "The timetable fills up by itself, and the busy evenings turn yellow."];
        }
        const legend = [0, 1, 2, 3, 4].map(level => make("span", {}, make("i", {className: `level-${level}`}), level ? `${level > 1 ? "" : "up to "}${Number((level * step).toFixed(2))}` : "nobody"));
        const young = Date.now() / HOUR - since < 14 * 24;
        return ["People usually in voice:", make("span", {}, ...legend), young ? `Counting since ${date(since * HOUR)}, so this gets better every week.` : ""];
    });
}

/** Lay the events on the timetable. Those at the same time overlap, so that each name stays readable */
function drawSlips(now, first) {
    const place = moment => (moment.getHours() + moment.getMinutes() / 60 + 24 - FIRST_HOUR) % 24 / 24;
    const slips = [];
    for (let column = 0; column < 7; column++) {
        const from = midnight(first, column).setHours(FIRST_HOUR), to = midnight(first, column + 1).setHours(FIRST_HOUR);
        let lanes = [], until = 0;
        for (const event of state.events) {
            const start = new Date(event.start);
            const end = event.end ? new Date(event.end) : new Date(Math.max(Number(start) + HOUR, event.running ? now : 0));
            if (start >= to || end <= from) continue;
            const top = start > from ? place(start) : 0;
            const bottom = Math.max(end < to ? place(end) : 1, Math.min(1, top + 1 / 24));
            if (top >= until) lanes = [];
            const free = lanes.findIndex(lane => lane <= top);
            const lane = free < 0 ? lanes.length : free;
            lanes[lane] = bottom;
            until = Math.max(top >= until ? 0 : until, bottom);
            slips.push({event, column, top, bottom, lane, lanes});
        }
    }
    const line = place(now);
    fill($("slips"), [slips.map(({event: {id, name, start, end}, ...where}) => [id, name, start, end, where]), line], () => [
        ...slips.map(({event, column, top, bottom, lane, lanes}) => {
            const slip = make("button", {
                className: "slip tip-on", id: `slip-${event.id}-${column}`, ariaLabel: `${event.name}\n${when(event)}`,
                onclick: () => {
                    $(`event-${event.id}`).scrollIntoView({block: "center"});
                    $(`event-${event.id}`).focus();
                },
            }, event.name);
            const shift = lane * 0.88 / (lanes.length + 1);
            // Not the whole width: the shade stays visible beside it
            const box = {left: (column + shift) / 7, width: (0.88 - shift) / 7, top, height: bottom - top};
            for (const [side, part] of Object.entries(box)) slip.style[side] = `${part * 100}%`;
            return slip;
        }),
        make("i", {className: "now"}),
    ]);
    $("slips").lastChild.style.top = `${line * 100}%`;
}

function drawEvent(event) {
    const {id, name, running} = event;
    const button = (key, text, onclick) => make("button", {id: `${key}-${id}`, ariaLabel: `${text}: ${name}`, disabled: !state.may.events, onclick}, text);
    const ask = (action, verb, what = "It disappears from Discord for everyone.") => button(action, `${verb} event`, async () => {
        if (await sure(`${verb} “${name}”?`, `${what} This cannot be undone.`, `${verb} event`)) change(`events/${id}/${action}`, {});
    });
    const channel = state.voice_channels.find(({id}) => id === event.channel);
    const opened = names.get(id)?.count === event.interested;
    const item = make("li", {id: `event-${id}`, tabIndex: -1},
        make("h3", {}, name),
        make("p", {}, running ? make("b", {className: "running"}, "Running now. ") : "", when(event)),
        make("p", {}, event.location || channel?.name || "In a voice channel"));
    if (event.description) item.append(make("p", {className: "text"}, event.description));
    if (event.reminder && !running) item.append(make("p", {className: "soft"}, "With a reminder one hour before."));
    item.append(make("p", {className: "links"},
        event.interested ? make("button", {id: `who-${id}`, className: "link", ariaExpanded: opened, onclick: () => toggleNames(event, opened)},
            `${plural(event.interested, "person is", "people are")} interested`) : make("span", {className: "soft"}, "Nobody is interested yet"),
        make("a", {id: `open-${id}`, href: event.url, target: "_blank", rel: "noreferrer", ariaLabel: `Open in Discord: ${name}`}, "Open in Discord")));
    if (opened) item.append(make("p", {}, names.get(id).text));
    item.append(make("div", {className: "buttons"}, button("change", "Change", () => openEvent(event)),
        ...(running ? [ask("end", "End")] : [ask("start", "Start", "Discord tells everyone who is interested."), ask("cancel", "Cancel")])));
    return item;
}

async function toggleNames({id, interested}, opened) {
    if (opened) names.delete(id);
    else {
        const {ok, status, data} = await api(`/api/servers/${server}/events/${id}/people`);
        if (!ok) return say(status ? data.message : LOST, true);
        names.set(id, {count: interested, text: data.join(", ")});
    }
    if (state) drawPlan();
}

/* The window for an event */

function openEvent(event, start) {
    editing = event;
    $("event-form").reset();
    const from = new Date(event ? event.start : start), end = event ? event.end : from - -2 * HOUR;
    lasts = end ? new Date(end) - from : 2 * HOUR;
    write($("event-title"), event ? "Change the event" : "New event");
    write($("event-save"), event ? "Save changes" : "Create event");
    write($("event-answer"), "");
    $("name").value = event?.name || "";
    $("description").value = event?.description || "";
    $("start").value = local(from);
    $("start").disabled = Boolean(event?.running);
    $("end").value = end ? local(new Date(end)) : "";
    choose($("where"), [...channels(state.voice_channels), ["", "Somewhere else"]], event ? event.channel || "" : state.voice_channels[0]?.id || "");
    $("place").value = event?.location || "";
    choose($("announce"), [["", "Do not announce it"], ...channels(state.text_channels)], "");
    $("announce-field").hidden = Boolean(event);
    $("remind").checked = Boolean(event?.reminder);
    checkEvent();
    $("event").showModal();
    $("name").focus();
}

/** Show what fits to the fields that are filled in */
function checkEvent() {
    const elsewhere = !$("where").value;
    $("place-field").hidden = !elsewhere;
    $("place").required = $("end").required = elsewhere;
    const people = $("start").value && usually(new Date($("start").value));
    write($("usual"), people === "" || people === undefined ? "" : `Usually ${people ? plural(people, "person", "people") : "nobody"} in voice at that time.`);
    // The bot posts the reminder where it announced the event
    $("remind").disabled = editing ? !editing.reminder : !$("announce").value;
    if ($("remind").disabled) $("remind").checked = false;
    write($("remind-help"), !$("remind").disabled ? "" : editing ? "A reminder can only be chosen when the event is made." : "Choose a channel for the announcement first.");
}

async function saveEvent() {
    // The same text means the same moment, also in the hour that comes twice when the clocks go back
    const moment = (field, old) => !field.value ? null : old && field.value === local(new Date(old)) ? old : new Date(field.value).toISOString();
    const body = {
        name: $("name").value.trim(), description: $("description").value.trim(),
        start: moment($("start"), editing?.start), end: moment($("end"), editing?.end),
        channel: $("where").value || null, location: $("where").value ? null : $("place").value.trim(), remind: $("remind").checked,
    };
    if (!editing) body.announce = $("announce").value || null;
    if (await change(editing ? `events/${editing.id}` : "events", body)) $("event").close();
}

/** Ask first. True when the person means it */
function sure(title, text, yes) {
    write($("sure-title"), title);
    write($("sure-text"), text);
    write($("sure-yes"), yes);
    $("sure").showModal();
    return new Promise(done => {
        $("sure").onclose = () => done(false);
        $("sure-yes").onclick = () => {
            done(true);
            $("sure").close();
        };
    });
}

/* Members */

const collator = new Intl.Collator("el", {numeric: true, sensitivity: "base"});
/** For searching: γιωργος finds Γιώργος */
const fold = text => text.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase().replaceAll("ς", "σ");

function drawMembers({since, hours, members}) {
    const days = range(), last = `in the last ${LAST[days]}`;
    const active = members.filter(({messages, voice}) => messages || voice).length;
    write($("active"), since === null ? "Who is around" : `${active} of ${plural(members.length, "person was", "people were")} active ${last}`);
    write($("counting"), since === null ? "Nothing is counted yet. This page fills up by itself when people write or talk."
        : `Counting since ${date(since * HOUR)}. Nothing from before that day is in these numbers.`);
    $("charts").hidden = since === null;
    drawCharts($("charts"), {since, hours}, range());
    const month = Math.floor(Date.now() / HOUR) - 30 * 24;
    const known = since !== null && since <= month;
    $("away").disabled = !known;
    write($("away-text"), `Not active for 30 days${known || since === null ? "" : ` (known from ${date((since + 30 * 24) * HOUR)} on)`}`);
    const wanted = fold($("search").value.trim());
    const {by, down} = sort;
    const found = members
        .filter(({name}) => fold(name).includes(wanted))
        .filter(({last, joined}) => !known || !$("away").checked || (last ?? 0) < month && Date.parse(joined ?? 0) < month * HOUR)
        .sort((a, b) => (a[by] === null) - (b[by] === null)
            || (typeof a[by] === "string" ? collator.compare(a[by], b[by]) : a[by] - b[by]) * (down ? -1 : 1) || collator.compare(a.name, b.name));
    for (const cell of all("[data-sort]")) cell.ariaSort = cell.dataset.sort !== by ? null : down ? "descending" : "ascending";
    write($("found"), found.length === members.length ? plural(found.length, "person", "people") : `${found.length} of ${plural(members.length, "person", "people")}`);
    fill($("rows"), [found, range(), midnight(new Date())], () => found.map(member => {
        const {id, name, avatar, messages, voice, afk, last, joined, points, badges} = member;
        const picture = make("img", {src: avatar, alt: "", width: 28, height: 28, loading: "lazy"});
        picture.onerror = () => { picture.style.visibility = "hidden"; };
        const marks = badges.flatMap(([emoji, label]) => [" ", make("span", {className: "tip-on", role: "img", ariaLabel: label}, emoji)]);
        const cell = (text, value) => make("td", {className: value ? "" : "soft"}, text);
        return make("tr", {},
            make("th", {scope: "row"}, make("button", {id: `person-${id}`, onclick: () => openPerson(member, since, days)}, picture, make("span", {}, make("bdi", {}, name), ...marks))),
            cell(messages.toLocaleString("en-GB"), messages), cell(duration(voice), voice), cell(duration(afk), afk),
            cell(last === null ? "not yet" : ago(last), last), cell(joined ? date(new Date(joined)) : "unknown", joined), cell(String(points), points));
    }));
}

/** The numbers of each day, or of seven days together when there are too many for a chart. Days before the counting began are left out */
function daily({since, hours}, days) {
    const sums = {}, list = [], now = new Date();
    for (const [hour, messages, voice] of hours) {
        const sum = sums[midnight(new Date(hour * HOUR))] ??= {messages: 0, voice: 0};
        sum.messages += messages;
        sum.voice += voice;
    }
    const counted = midnight(new Date(Math.min(now, since === null ? now : since * HOUR)));
    for (let start = new Date(Math.max(counted, midnight(now, 1 - days))); start <= now; start = midnight(start, 1)) {
        list.push({start, messages: 0, voice: 0, ...sums[start]});
    }
    if (list.length < 100) return list;
    const weeks = [];
    for (let i = list.length % 7; i < list.length; i += 7) {
        const total = key => list.slice(i, i + 7).reduce((sum, one) => sum + one[key], 0);
        weeks.push({start: list[i].start, week: true, messages: total("messages"), voice: total("voice")});
    }
    return weeks;
}

function drawCharts(box, data, days) {
    const list = daily(data, Number(days));
    const open = box.querySelector("details")?.open;
    const each = list[0].week ? "week" : "day";
    fill(box, list, () => [
        chart(`Messages per ${each}`, "messages", list, ({messages}) => messages, ({messages}) => plural(messages, "message")),
        chart(`Hours in voice per ${each}`, "voice", list, ({voice}) => voice / 60, ({voice}) => `${duration(voice)} in voice`),
        make("details", {open}, make("summary", {}, "Show these numbers as a table"), make("table", {},
            make("thead", {}, make("tr", {}, ...[each === "day" ? "Day" : "Week from", "Messages", "In voice"].map(text => make("th", {scope: "col"}, text)))),
            make("tbody", {}, ...list.toReversed().map(({start, messages, voice}) => make("tr", {},
                make("th", {scope: "row"}, day(start)), make("td", {}, messages.toLocaleString("en-GB")), make("td", {}, duration(voice)))))))]);
}

function chart(title, kind, list, value, text) {
    const top = roundUp(Math.max(2, ...list.map(value)), [1, 1.5, 2, 3, 4, 5, 6, 8]);
    const every = Math.ceil(list.length / 5);
    const plot = make("div", {className: `plot ${kind}`, role: "group", ariaLabel: title});
    for (const part of [1, 0.5, 0]) {
        const line = make("span", {className: "line", ariaHidden: "true"}, (top * part).toLocaleString("en-GB"));
        line.style.bottom = `${part * 100}%`;
        plot.append(line);
    }
    list.forEach((one, i) => {
        const column = make("i");
        column.style.height = `${value(one) / top * 100}%`;
        const bar = make("span", {className: "bar tip-on", role: "img", tabIndex: i ? -1 : 0, ariaLabel: `${text(one)}\n${one.week ? "Seven days from " : ""}${day(one.start)}`}, column);
        if (i % every === 0) bar.append(make("small", {ariaHidden: "true"}, day(one.start).replace(/^\D+/, "")));
        plot.append(bar);
    });
    arrows(plot, ".bar", Infinity);
    return make("figure", {}, make("figcaption", {}, title), plot);
}

async function openPerson({id, name, messages, voice, afk, last, joined, points, badges}, since, days) {
    const facts = roles => $("facts").replaceChildren(...[
        ["Joined", joined ? date(new Date(joined)) : "unknown"],
        ["Last active", last === null ? "not yet" : ago(last)],
        [`Last ${LAST[days]}`, `${plural(messages, "message")}, ${duration(voice)} in voice, ${duration(afk)} AFK`],
        ["!guess points", points],
        ["Badges", badges.map(badge => badge.join("\u00a0")).join(", ") || "none"],
        ["Roles", roles],
    ].flatMap(([term, text]) => [make("dt", {}, term), make("dd", {}, String(text))]));
    write($("person-name"), name);
    facts("…");
    $("person").dataset.member = id;
    fill($("person-charts"), "", () => []);
    $("person").showModal();
    const data = await statistics(`/api/servers/${server}/members/${id}?days=${days}`);
    if (!$("person").open || $("person").dataset.member !== id) return;
    facts(data ? data.roles.join(", ") || "none" : "could not be read, try again later");
    if (data) drawCharts($("person-charts"), {since, hours: data.hours}, days);
}

/* Post and settings */

function drawPost() {
    const {may, text_channels} = state;
    for (const select of all(".text-channels")) {
        const chosen = text_channels.some(({id}) => id === select.value) ? select.value : "";
        choose(select, [["", "Choose a channel"], ...channels(text_channels)], chosen);
    }
    $("no-channels").hidden = text_channels.length > 0;
    $("no-everyone").hidden = may.everyone;
    $("everyone").disabled = !may.everyone;
    if (!may.everyone) $("everyone").checked = false;
    $("no-polls").hidden = may.polls;
    $("poll-fields").disabled = !may.polls;
}

function moreAnswers() {
    const [next, ...others] = all("#answers [hidden]");
    next.hidden = false;
    next.focus();
    $("more").hidden = !others.length;
}

async function sendMessage() {
    const everyone = $("everyone").checked;
    if (everyone && !await sure("Ping everyone?", `${plural(state.people, "person gets", "people get")} a notice from Discord.`, "Send and ping everyone")) return;
    if (!await change("message", {channel: $("message-channel").value, text: $("text").value, everyone})) return;
    $("text").value = "";
    $("everyone").checked = false;
}

async function startPoll() {
    const answers = all("#answers input").map(({value}) => value.trim()).filter(Boolean);
    const body = {channel: $("poll-channel").value, question: $("question").value.trim(), answers, days: $("poll-days").valueAsNumber, multiple: $("multiple").checked};
    if (await change("poll", body)) for (const input of [$("question"), ...all("#answers input")]) input.value = "";
}

function drawSettings() {
    const {afk_timeout, afk_channel, memory_channel, awards} = state.settings;
    if (!edited.has("afk")) $("afk").value = afk_timeout;
    if (!edited.has("awards")) $("awards").checked = awards;
    if (!edited.has("memory")) choose($("memory"), [["", "Do not post one"], ...channels(state.text_channels)], memory_channel || "");
    write($("afk-help"), afk_channel ? `The AFK channel is “${afk_channel}”.` : "This server has no AFK channel, so nobody is moved. Choose one in Discord's server settings.");
    write($("memory-help"), `What somebody wrote there on the same day in an earlier year, every day at ${clock(new Date().setUTCHours(10, 0))}.`);
}

async function saveSettings() {
    if (!edited.size) return say("Nothing is changed.");
    const values = {afk: {afk_timeout: $("afk").valueAsNumber}, memory: {memory_channel: $("memory").value || null}, awards: {awards: $("awards").checked}};
    if (!await change("settings", Object.assign({}, ...[...edited].map(id => values[id])))) return;
    edited.clear();
    draw();
}

/* Keyboard and hints */

/** One stop for the tab key, and arrows to go from mark to mark */
function arrows(box, marks, across) {
    box.addEventListener("keydown", event => {
        const step = {ArrowLeft: -1, ArrowRight: 1, ArrowUp: -across, ArrowDown: across}[event.key];
        const list = [...box.querySelectorAll(marks)], from = list.indexOf(document.activeElement);
        if (!step || from < 0) return;
        event.preventDefault();
        const next = list[from + step];
        if (!next || Math.abs(step) === 1 && Math.floor(from / across) !== Math.floor((from + step) / across)) return;
        list[from].tabIndex = -1;
        next.tabIndex = 0;
        next.focus();
    });
}

/** The hint says the same as the label for screen readers */
function hint(event) {
    const tip = $("tip"), mark = event.target.closest?.(".tip-on");
    if (mark && tip.matches(":popover-open") && tip.textContent === mark.ariaLabel) return;
    tip.hidePopover?.();
    if (!mark || event.type === "focusin" && !mark.matches(":focus-visible")) return;
    write(tip, mark.ariaLabel);
    tip.showPopover?.();
    const box = mark.getBoundingClientRect();
    tip.style.left = `${Math.max(8, Math.min(box.left + box.width / 2 - tip.offsetWidth / 2, document.documentElement.clientWidth - tip.offsetWidth - 8))}px`;
    tip.style.top = `${box.top > tip.offsetHeight + 8 ? box.top - tip.offsetHeight - 6 : box.bottom + 6}px`;
}

/* Start */

const forms = {"login-form": login, "event-form": saveEvent, message: sendMessage, poll: startPoll, settings: saveSettings};
for (const [form, send] of Object.entries(forms)) {
    $(form)?.addEventListener("submit", event => {
        event.preventDefault();
        send();
    });
}
$("logout").onclick = async () => {
    const {ok} = await api("/logout", {});
    if (ok) showLogin();
    else say(LOST, true);
};
$("server").onchange = () => {
    if (!busy) say("");
    openServer($("server").value);
};
$("hours").onclick = ({target}) => {
    if (target.value && target.ariaDisabled !== "true") {
        // The hour that is running: from the next quarter on
        openEvent(null, Math.max(Number(target.value), Math.ceil((Date.now() + 60000) / HOUR * 4) * HOUR / 4));
    }
};
$("new-event").onclick = () => openEvent(null, best && best > new Date() ? best : midnight(new Date(), 1).setHours(21));
$("event-form").oninput = checkEvent;
$("start").onchange = () => {
    if ($("start").value && $("end").value) $("end").value = local(new Date($("start").value) - -lasts);
};
$("end").onchange = () => { lasts = Math.max(0, new Date($("end").value) - new Date($("start").value)) || 2 * HOUR; };
// Its button in the list was made anew when the change was saved
$("event").onclose = () => editing && $(`change-${editing.id}`)?.focus();
$("more").onclick = moreAnswers;
$("answers").onkeydown = event => {
    if (event.key !== "Enter" || event.isComposing) return;
    event.preventDefault();  // or the poll is posted before all the answers are in
    const next = event.target.nextElementSibling;
    (next && !next.hidden ? next : $("more")).focus();
};
$("settings").oninput = ({target}) => edited.add(target.id);
for (const button of all(".close")) button.onclick = () => button.closest("dialog").close();
for (const input of [$("search"), $("away"), $("range")]) input.oninput = draw;
for (const cell of all("[data-sort]")) {
    cell.firstChild.onclick = () => {
        const by = cell.dataset.sort;
        sort = {by, down: sort.by === by ? !sort.down : by !== "name"};
        draw();
    };
}
for (const type of ["pointerover", "pointermove", "focusin"]) document.addEventListener(type, hint);
document.addEventListener("keydown", ({key}) => { if (key === "Escape") $("tip").hidePopover?.(); });
document.addEventListener("scroll", () => {
    const tip = $("tip"), mark = document.activeElement;
    const stays = tip.matches(":popover-open") && tip.textContent === mark.ariaLabel;
    tip.hidePopover?.();
    // The arrow keys can scroll the page
    if (stays) hint({type: "focusin", target: mark});
}, true);
document.addEventListener("visibilitychange", poll);
window.addEventListener("hashchange", () => {
    if (!busy) say("");
    draw();
    window.scrollTo(0, 0);
});

arrows($("hours"), ".slot", 7);
if (document.body.dataset.in === "yes") start();
