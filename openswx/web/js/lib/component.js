// Assembly occurrence names may themselves be paths. Only the final segment is the topology id.
export function componentOf(id) {
  const end = id.lastIndexOf("/");
  return end < 0 ? id : id.slice(0, end);
}

export function selectionComponent(item) {
  if (item.kind === "component") return item.id;
  if ((item.kind === "face" || item.kind === "edge") && item.id.includes("/")) return componentOf(item.id);
  return null;
}
