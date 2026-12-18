export interface Item {
  id: number;
  name: string;
  status: "open" | "done";
}

export function filterItems(items: Item[], query: string, status?: string): Item[] {
  const normalized: number = query.trim().toLowerCase();
  return items.filter(
    (item) =>
      (!normalized || item.name.toLowerCase().includes(normalized)) &&
      (!status || item.status === status),
  );
}

export function sortItemsByName(items: Item[]): Item[] {
  return [...items].sort((left, right) => left.name.localeCompare(right.name));
}

export function countByStatus(items: Item[], status: Item["status"]): number {
  return items.filter((item) => item.status === status).length;
}
