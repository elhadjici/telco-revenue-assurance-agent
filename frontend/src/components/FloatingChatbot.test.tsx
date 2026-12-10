import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, vi } from "vitest";
import type { SseEvent } from "@/api/chat";
import { FloatingChatbot } from "@/components/FloatingChatbot";

const chat = vi.hoisted(() => ({
  createSession: vi.fn(),
  streamTurn: vi.fn(),
}));

vi.mock("@/api/chat", () => ({
  createSession: chat.createSession,
  streamTurn: chat.streamTurn,
  SessionExpiredError: class SessionExpiredError extends Error {},
}));

function turn(events: SseEvent[]) {
  return (async function* () {
    for (const event of events) yield await Promise.resolve(event);
  })();
}

const FIRST_ANSWER: SseEvent[] = [
  { type: "tool_call", name: "investigate_churn", arguments: {}, result: {} },
  { type: "text", content: "North: churn 9.0% vs 8.3% overall.\n\nRecommendation: Retention outreach.\n\n" },
  {
    type: "suggestions",
    items: [
      "List the 149 at-risk customers in North by risk",
      "Examine the highest-risk customer, CUST0011108",
    ],
  },
];

beforeEach(() => {
  chat.createSession.mockReset().mockResolvedValue("session-1");
  chat.streamTurn.mockReset();
});

it("shows the answer with its line breaks and the next checks as buttons", async () => {
  const user = userEvent.setup();
  chat.streamTurn.mockReturnValueOnce(turn(FIRST_ANSWER));

  render(<FloatingChatbot />);
  await user.click(screen.getByRole("button", { name: "Ask AI" }));
  await user.type(screen.getByLabelText("Question"), "Why is churn high?");
  await user.click(screen.getByRole("button", { name: "Send" }));

  const conversation = screen.getByRole("log");
  expect(await within(conversation).findByText(/Recommendation: Retention outreach/)).toBeInTheDocument();
  const checks = within(conversation).getByRole("group", { name: "Suggested next checks" });
  expect(within(checks).getAllByRole("button").map((b) => b.textContent)).toEqual([
    "List the 149 at-risk customers in North by risk",
    "Examine the highest-risk customer, CUST0011108",
  ]);
  expect(chat.streamTurn).toHaveBeenCalledWith("session-1", "Why is churn high?");
});

it("sends a next check when clicked and keeps only the newest checks clickable", async () => {
  const user = userEvent.setup();
  chat.streamTurn.mockReturnValueOnce(turn(FIRST_ANSWER)).mockReturnValueOnce(
    turn([
      { type: "text", content: "Customers 1–149 of 149.\n\n" },
      { type: "suggestions", items: ["Examine the top customer, CUST0011108"] },
    ]),
  );

  render(<FloatingChatbot />);
  await user.click(screen.getByRole("button", { name: "Ask AI" }));
  await user.type(screen.getByLabelText("Question"), "Why is churn high?");
  await user.click(screen.getByRole("button", { name: "Send" }));

  await user.click(await screen.findByRole("button", { name: "List the 149 at-risk customers in North by risk" }));

  await waitFor(() =>
    expect(chat.streamTurn).toHaveBeenLastCalledWith("session-1", "List the 149 at-risk customers in North by risk"),
  );
  const conversation = screen.getByRole("log");
  expect(within(conversation).getAllByText("List the 149 at-risk customers in North by risk")[0]).toBeInTheDocument();
  expect(await screen.findByRole("button", { name: "Examine the top customer, CUST0011108" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Examine the highest-risk customer, CUST0011108" })).toBeDisabled();
});

it("fills a suggested question and closes with Escape", async () => {
  const user = userEvent.setup();

  render(<FloatingChatbot />);

  await user.click(screen.getByRole("button", { name: "Ask AI" }));
  await user.click(screen.getByRole("button", { name: "Which region needs attention first?" }));
  expect(screen.getByLabelText("Question")).toHaveValue("Which region needs attention first?");

  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog", { name: "AI assistant" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Ask AI" })).toHaveFocus();
});
