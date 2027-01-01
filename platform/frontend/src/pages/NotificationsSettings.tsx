// NotificationsSettings — the Telegram tab of the Settings page.
//
// The customer saves their own bot token + chat_id (the backend stores them
// on the user record); dispatch resolves saved-settings first, then the
// environment, and skips quietly when neither exists. The test button proves
// the wiring end-to-end without touching any strategy.
import { useEffect, useState } from "react";
import { authApi } from "../api/client";

type Settings = {
  telegram_token: string | null;
  telegram_chat_id: string | null;
  telegram_enabled: boolean;
};

export function NotificationsSettings() {
  const [token, setToken] = useState("");
  const [chatId, setChatId] = useState("");
  const [enabled, setEnabled] = useState(true);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState<string | null>(null);
  const [formErr, setFormErr] = useState<string | null>(null);
  const [testVerdict, setTestVerdict] = useState<string | null>(null);

  const load = async () => {
    setLoadErr(null);
    try {
      const s: Settings = await authApi.notifications();
      setToken(s.telegram_token ?? "");
      setChatId(s.telegram_chat_id ?? "");
      setEnabled(s.telegram_enabled);
    } catch (e) {
      setLoadErr((e as Error)?.message ?? "failed to load your settings");
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const save = async () => {
    setBusy(true);
    setFormErr(null);
    setSaved(null);
    try {
      const s: Settings = await authApi.saveNotifications({
        telegram_token: token.trim() || null,
        telegram_chat_id: chatId.trim() || null,
        telegram_enabled: enabled,
      });
      setToken(s.telegram_token ?? "");
      setChatId(s.telegram_chat_id ?? "");
      setEnabled(s.telegram_enabled);
      setSaved("Notification settings saved.");
    } catch (e) {
      setFormErr((e as Error)?.message ?? "could not save the settings");
    } finally {
      setBusy(false);
    }
  };

  const sendTest = async () => {
    setBusy(true);
    setTestVerdict(null);
    try {
      const r = await authApi.testNotifications();
      setTestVerdict(
        r.sent ? "Test message dispatched — check your Telegram."
               : `Not sent: ${r.detail}`,
      );
    } catch (e) {
      setTestVerdict((e as Error)?.message ?? "test dispatch failed");
    } finally {
      setBusy(false);
    }
  };

  const input =
    "w-full mt-1 rounded border border-border bg-black/40 px-3 py-2 text-sm text-slate-200 outline-none focus:border-accent";

  return (
    <div className="space-y-6 max-w-3xl">
      <div>
        <h2 className="text-lg font-semibold">Telegram notifications</h2>
        <p className="text-sm text-slate-400">
          Your own bot token and chat id. Dispatch resolves your saved
          settings first, then the server environment; missing credentials
          skip quietly — an alert never breaks a strategy run.
        </p>
      </div>

      {loadErr && <div className="badge badge-err">{loadErr}</div>}

      <div className="panel p-4 space-y-3">
        <label className="block text-sm">
          <span className="text-slate-300">Telegram bot token</span>
          <input
            className={input}
            type="password"
            value={token}
            placeholder="123456789:AA…  (from @BotFather)"
            onChange={(e) => setToken(e.target.value)}
          />
        </label>
        <label className="block text-sm">
          <span className="text-slate-300">Chat id</span>
          <input
            className={input}
            type="text"
            value={chatId}
            placeholder="e.g. 123456789  (from @userinfobot)"
            onChange={(e) => setChatId(e.target.value)}
          />
        </label>
        <label className="flex items-center gap-2 text-sm text-slate-300">
          <input
            type="checkbox"
            checked={enabled}
            onChange={(e) => setEnabled(e.target.checked)}
          />
          Telegram notifications enabled
        </label>

        {formErr && <div className="badge badge-err">{formErr}</div>}
        {saved && <div className="badge badge-ok">{saved}</div>}

        <div className="flex gap-2">
          <button className="btn btn-primary" onClick={save} disabled={busy}>
            {busy ? "…" : "Save"}
          </button>
          <button
            className="btn"
            onClick={sendTest}
            disabled={busy}
            title="Send a test message with your saved settings"
          >
            Send test message
          </button>
        </div>
        {testVerdict && <p className="text-xs text-slate-400">{testVerdict}</p>}
      </div>
    </div>
  );
}
