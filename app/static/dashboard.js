const dashboard = document.getElementById("dashboard");

dashboard.addEventListener("htmx:beforeSwap", (event) => {
  if (event.detail.target !== dashboard || !event.detail.shouldSwap) return;

  const openRequestIds = Array.from(
    dashboard.querySelectorAll(".waiting-request[open]"),
    (request) => request.id,
  );
  if (openRequestIds.length === 0) return;

  dashboard.addEventListener("htmx:afterSwap", () => {
    for (const id of openRequestIds) {
      const request = document.getElementById(id);
      if (request) request.open = true;
    }
  }, { once: true });
});
