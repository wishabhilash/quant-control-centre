// Settings — the user's own surface, now tabbed: Account Settings (the
// original account + password view) and Notifications (Telegram).
// The route key stays "account" (no navigation churn); the sidebar label
// is "Settings".
import { useState } from "react";
import { AccountSettings } from "./AccountSettings";
import { NotificationsSettings } from "./NotificationsSettings";

type Tab = "account" | "notifications";

const TABS: { key: Tab; label: string }[] = [
  { key: "account", label: "Account Settings" },
  { key: "notifications", label: "Notifications" },
];

export function SettingsPage() {
  const [tab, setTab] = useState<Tab>("account");

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-xl font-semibold">Settings</h1>
        <p className="text-sm text-slate-400">Your account and alerts.</p>
      </div>

      <div className="flex gap-2">
        {TABS.map((t) => (
          <button
            key={t.key}
            onClick={() => setTab(t.key)}
            className={
              "px-3 py-1.5 rounded text-sm border transition-colors " +
              (tab === t.key
                ? "border-accent text-slate-100 bg-white/5"
                : "border-border text-slate-400 hover:text-slate-200")
            }
          >
            {t.label}
          </button>
        ))}
      </div>

      {tab === "account" && <AccountSettings />}
      {tab === "notifications" && <NotificationsSettings />}
    </div>
  );
}
