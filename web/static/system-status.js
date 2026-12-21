
(() => {
    const panel = document.getElementById("system-status");
    if (!panel) return;
    async function updateSystemStatus() {
        try {
            const response = await fetch("/system/status", {cache: "no-store"});
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Supervision indisponible.");
            for (const [name, status] of Object.entries(result.services || {})) {
                const target = document.getElementById(`system-${name}`);
                if (target) target.textContent = status;
            }
            document.getElementById("system-transport").textContent = result.transport;
            document.getElementById("system-sooperlooper").textContent =
                `${result.sooperlooper}${result.looper_count ? ` · ${result.looper_count} loop(s)` : ""}`;
            const sync = document.getElementById("system-sync");
            if (
                result.services?.jack === "active" &&
                result.transport === "connected" &&
                result.sooperlooper === "active"
            ) {
                sync.textContent = "Tous les services répondent";
                sync.className = "success";
            } else {
                sync.textContent = "Services incomplets";
                sync.className = "warning";
            }
        } catch (error) {
            panel.querySelectorAll("[data-system-state]").forEach(target => {
                target.textContent = "indisponible";
            });
            const sync = document.getElementById("system-sync");
            sync.textContent = "Indisponible";
            sync.className = "error";
        }
    }
    updateSystemStatus();
    window.setInterval(updateSystemStatus, 5000);
})();
