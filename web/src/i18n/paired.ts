// Both languages must expose exactly the same keys and interpolation names.
type Slots<S extends string> = S extends `${string}{${infer K}}${infer Tail}` ? K | Slots<Tail> : never;
export type Paired<Source extends Record<string, string>, Target extends Record<string, string>> = {
  [K in keyof Source]: K extends keyof Target
    ? [Slots<Source[K]>, Slots<Target[K]>] extends [Slots<Target[K]>, Slots<Source[K]>]
      ? Target[K]
      : never
    : never;
} & Record<Exclude<keyof Target, keyof Source>, never>;

type Values = Record<string, string | number>;
type Params<S extends string, L> = [Slots<S>] extends [never]
  ? [params?: undefined, locale?: L]
  : [params: Record<Slots<S>, string | number>, locale?: L];

export type ReadingArgs<Messages extends Record<string, string>, Key extends string, L> = Key extends
  `matters.${string}` | `sessions.${string}`
  ? Key extends keyof Messages
    ? Params<Messages[Key], L>
    : [unknownKey: never]
  : [params?: Values, locale?: L];
