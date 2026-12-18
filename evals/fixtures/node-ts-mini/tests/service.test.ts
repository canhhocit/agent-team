import assert from "node:assert/strict";
import test from "node:test";
import { countByStatus, filterItems, sortItemsByName } from "../src/service.ts";

test("filterItems matches a name without changing the source list", () => {
  const items = [
    { id: 1, name: "Alpha", status: "open" as const },
    { id: 2, name: "Beta", status: "done" as const },
  ];
  assert.deepEqual(filterItems(items, "alp"), [items[0]]);
  assert.equal(items.length, 2);
});

test("filterItems can filter by status and matches all for an empty query", () => {
  const items = [
    { id: 1, name: "Alpha", status: "open" as const },
    { id: 2, name: "Beta", status: "done" as const },
  ];
  assert.deepEqual(filterItems(items, "", "done"), [items[1]]);
  assert.equal(filterItems(items, "").length, 2);
});

test("sort and count helpers do not mutate their input", () => {
  const items = [
    { id: 1, name: "Zulu", status: "open" as const },
    { id: 2, name: "Alpha", status: "open" as const },
  ];
  assert.deepEqual(sortItemsByName(items).map((item) => item.name), ["Alpha", "Zulu"]);
  assert.equal(countByStatus(items, "open"), 2);
  assert.equal(items[0].name, "Zulu");
});
