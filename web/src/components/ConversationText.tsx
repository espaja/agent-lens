import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { t } from "../i18n/locale";

// Transcripts are untrusted. Do not load remote images, execute HTML, or open local files.
export default function ConversationText({ text }: { text: string }) {
  return (
    <div className="chat-prose">
      <Markdown
        remarkPlugins={[remarkGfm]}
        skipHtml
        components={{
          img: ({ alt }) => <span>{alt}</span>,
          a: ({ href, children }) =>
            href && /^https?:\/\//i.test(href) ? (
              <a href={href} target="_blank" rel="noopener noreferrer">
                {children}
              </a>
            ) : (
              <span>{children}</span>
            ),
          pre: ({ children }) => (
            <details className="mt-original">
              <summary>{t("sessions.archive.original")}</summary>
              <pre>{children}</pre>
            </details>
          ),
          table: ({ children }) => (
            <div className="chat-table">
              <table>{children}</table>
            </div>
          ),
        }}
      >
        {text}
      </Markdown>
    </div>
  );
}
