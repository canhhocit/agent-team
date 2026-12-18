async function loadTasks() {
  const status = document.querySelector("#status-filter").value;
  const query = status ? `?status=${encodeURIComponent(status)}` : "";
  const response = await fetch(`/tasks${query}`);
  const tasks = await response.json();
  document.querySelector("#message").textContent = `${tasks.length} tasks`;
  const list = document.querySelector("#tasks");
  list.replaceChildren(
    ...tasks.map((task) => {
      const item = document.createElement("li");
      item.textContent = `${task.title} - ${task.status}`;
      return item;
    }),
  );
}

document.querySelector("#status-filter").addEventListener("change", loadTasks);
loadTasks();
