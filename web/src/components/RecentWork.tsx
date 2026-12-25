import { createContext, useContext } from "react";
import { useLocale, type Locale } from "../i18n/locale";
import "../styles/recent-work.css";

export const ReadingLocale = createContext<Locale | null>(null);
export function useReadingLocale() {
  const locale = useLocale();
  return useContext(ReadingLocale) ?? locale;
}
export type Copy = Record<Locale, string>;
export type Change = { text: Copy; at: number; refs: string[] };
export type Item = {
  id: string;
  title: Copy;
  now: Copy;
  boundary: Copy;
  events: Change[];
  sessions: number;
  incomplete: boolean;
};
export type Topic = { id: string; title: Copy; summary: Copy; items: Item[] };
type Evidence = {
  origin: number;
  at: number;
  turn: number;
  app?: string;
  sid?: string;
  archived?: boolean;
  status: string;
  question?: string;
  answer?: string;
};
export type Reading = {
  start: number;
  end: number;
  asOf: number;
  revision?: string;
  layouts?: unknown[];
  layoutUnavailable?: boolean;
  projects: Topic[];
  citedSessions: number;
  sessions: number;
  turns: number;
  failed: number;
  malformed: number;
  evidence: Record<string, Evidence>;
  later: {
    at: number;
    app: string;
    sid: string;
    turn: number;
    title: string;
    turns: number;
    reply: string;
    previous: Copy[];
  }[];
};
export type OpenTurn = (id: string, turn: number, citation?: { ref: string; revision: string }) => void;
