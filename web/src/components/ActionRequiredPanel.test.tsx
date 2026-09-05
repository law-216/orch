import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { ActionRequiredPanel } from "./ActionRequiredPanel";

describe("ActionRequiredPanel", () => {
  it("renders the exact human question and calls onSubmit with the typed answer", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);

    render(
      <ActionRequiredPanel
        stageTitle="Design the schema"
        questions={["Should the primary key be a UUID or an auto-increment integer?"]}
        onSubmit={onSubmit}
        submitting={false}
      />
    );

    expect(screen.getByText("Action required — Design the schema")).toBeInTheDocument();
    expect(
      screen.getByText("Should the primary key be a UUID or an auto-increment integer?")
    ).toBeInTheDocument();

    const submitButton = screen.getByRole("button", { name: "Submit" });
    expect(submitButton).toBeDisabled();

    await user.type(screen.getByLabelText("Should the primary key be a UUID or an auto-increment integer?"), "UUID");
    expect(submitButton).toBeEnabled();

    await user.click(submitButton);

    expect(onSubmit).toHaveBeenCalledWith(["UUID"]);
  });

  it("shows the submit error message from a failed answer call", () => {
    render(
      <ActionRequiredPanel
        stageTitle="Design the schema"
        questions={["Q?"]}
        onSubmit={vi.fn()}
        submitting={false}
        submitError="AnswerNotRecorded: wrong number of answers."
      />
    );

    expect(screen.getByRole("alert")).toHaveTextContent("AnswerNotRecorded: wrong number of answers.");
  });
});
