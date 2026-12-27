const paths = {
  works: "M3 6h18v14H3z M3 6l1-3h17l-1 3 M8 3 7 6m7-3-1 3 M10 10l5 3-5 3z",
  actors:
    "M16 20v-2a5 5 0 0 0-5-5H8a5 5 0 0 0-5 5v2 M13 7a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0 M17 4q5 3 0 6 M18 13q4 1 3 7",
  categories: "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
  rankings: "M3 20V10h6v10H3Zm6 0V4h6v16H9Zm6 0v-7h6v7h-6Z",
  swipe: "M7 3h10v18H7z M3 6v12m18-12v12 M11 10l3 2-3 2z",
  tvbox: "M3 5h18v13H3z M8 21h8 M10 9l4 2.5-4 2.5z",
  subscriptions: "M5 10a7 7 0 0 1 14 0c0 5 2 5 2 7H3c0-2 2-2 2-7 M10 20q2 2 4 0",
  tasks: "M9 5H5v16h14V5h-4 M9 3h6v4H9z M8 14l3 3 5-6",
  settings:
    "M10 2h4l1 3 2 .9L20 5l2 4-2 2v2l2 2-2 4-3-.9-2 .9-1 3h-4l-1-3-2-.9-3 .9-2-4 2-2v-2L2 9l2-4 3 .9L9 5Z M15.5 12a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0",
  refresh: "M20 10a8.2 8.2 0 0 0-15-3L3 10m0-6v6h6 M4 14a8.2 8.2 0 0 0 15 3l2-3m0 6v-6h-6",
  play: "M6 4l14 8-14 8z",
  search: "M17.5 10.5a7 7 0 1 1-14 0 7 7 0 1 1 14 0Zm-2 5L21 21",
  list: "M3 5h2M3 12h2M3 19h2M9 5h12M9 12h12M9 19h12",
  copy: "M8 8h12v13H8z M4 16V3h12",
  close: "M6 6l12 12m0-12L6 18",
  filter:
    "M3 7h5m5 0h8M3 17h9m5 0h4 M13 7a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0 M17 17a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0",
  more: "M5 12h.01M12 12h.01M19 12h.01",
  book: "M6 3h12v18l-6-4-6 4Z",
  tag: "M3 4h9l9 9-8 8-10-10Z M8 8h.25",
  folder: "M3 5h7l2 2h9v12H3Z M3 10h18",
  document: "M5 3h9l5 5v13H5z M14 3v6h5 M9 13h6 M9 17h4",
  star: "m12 2.8 2.9 6 6.6.9-4.8 4.7 1.2 6.5-5.9-3.1-5.9 3.1 1.2-6.5-4.8-4.7 6.6-.9z",
  prev: "m14 6-6 6 6 6",
  next: "m10 6 6 6-6 6",
  time: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M12 7v5l3 2",
  sort: "M4 6h16M4 12h11M4 18h6",
  save: "M4 4h13l3 3v13H4z M8 4v6h8V4 M8 20v-6h8v6",
  down: "M6 9l6 6 6-6",
  up: "M5 11l7-7 7 7M12 4v16",
  shuffle: "M3 6h2c6 0 8 12 14 12h2m-3-3 3 3-3 3 M3 18h2c2 0 3-2 4-3m6-7c1-1 2-2 4-2h2m-3-3 3 3-3 3",
};

export type IconName = keyof typeof paths;

export function Icon({
  name,
  size = 18,
  filled = false,
}: {
  name: IconName;
  size?: number;
  filled?: boolean;
}) {
  return (
    <svg
      className="mdc-icon"
      aria-hidden="true"
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill={filled ? "currentColor" : "none"}
      stroke="currentColor"
      strokeWidth={name === "more" ? 3.8 : 1.8}
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <path d={paths[name]} />
    </svg>
  );
}
