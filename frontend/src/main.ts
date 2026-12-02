import { ChartWorkspace } from "./workspace";

let workspace = new ChartWorkspace();
window.addEventListener("pagehide", () => workspace.destroy());
window.addEventListener("pageshow", event => {
  if (event.persisted) workspace = new ChartWorkspace();
});
