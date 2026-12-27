import { useState } from "react";
import { createRoot } from "react-dom/client";
import { Sun, Moon } from "lucide-react";
import "./styles/tokens.css";
import "./styles/recent-work.css";
import "./styles/reading-story.css";
import { ReadingLocale, type Reading } from "./components/RecentWork";
import ReadingStory from "./components/ReadingStory";

document.documentElement.lang = "zh-CN";
const data: Reading = JSON.parse(document.getElementById("reading")!.textContent!);
function LocalOverview() {
  const [zh, setZh] = useState(true);
  const [dark, setDark] = useState(false);
  return (
    <div className="rw-local">
      <header className="rw-local-top">
        <svg width="24" height="24" viewBox="0 0 32 32" aria-hidden="true">
          <rect width="32" height="32" rx="8" fill="var(--text-primary)" />
          <path
            d="M6 6h18a2.5 2.5 0 0 1 0 5H6a2.5 2.5 0 0 1 0-5Zm0 7.5h8L11.5 16l2.5 2.5H6a2.5 2.5 0 0 1 0-5Zm11 0h9a2.5 2.5 0 0 1 0 5h-9L14.5 16ZM6 21h14a2.5 2.5 0 0 1 0 5H6a2.5 2.5 0 0 1 0-5Z"
            fill="var(--surface-card)"
          />
        </svg>
        <strong>Backread</strong>
        <small>{zh ? "本机快照" : "Local snapshot"}</small>
        <button
          id="language"
          lang={zh ? "en" : "zh-CN"}
          onClick={() => {
            setZh(!zh);
            document.documentElement.lang = zh ? "en" : "zh-CN";
          }}
        >
          {zh ? "English" : "中文"}
        </button>
        <button
          id="theme"
          aria-label={zh ? "切换主题" : "Toggle theme"}
          aria-pressed={dark}
          onClick={() => {
            setDark(!dark);
            document.documentElement.classList.toggle("dark-film", !dark);
          }}
        >
          {dark ? <Sun size={17} /> : <Moon size={17} />}
        </button>
      </header>
      <main>
        <div className="rw-limit-width">
          <div className="rw-local-title">
            <h1>{zh ? "工作概览" : "Work overview"}</h1>
            <small>
              {zh ? "截至 " : "Through "}
              {new Date(data.end * 1000).toLocaleString(zh ? "zh-CN" : "en", {
                year: "numeric",
                month: "short",
                day: "numeric",
                hour: "2-digit",
                minute: "2-digit",
                hourCycle: "h23",
              })}
            </small>
          </div>
          <ReadingLocale.Provider value={zh ? "zh-CN" : "en"}>
            <ReadingStory data={data} />
          </ReadingLocale.Provider>
        </div>
      </main>
    </div>
  );
}
createRoot(document.getElementById("root")!).render(<LocalOverview />);
