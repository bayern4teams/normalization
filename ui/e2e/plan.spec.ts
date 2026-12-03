// The plan review screen, against the stubbed API: suggestions render as a
// per-table table with confidence and validated share; confident suggestions
// are ticked BY DEFAULT (owner 2026-11-26: the suggestion is the default
// choice — the reviewer unticks what is wrong); "Accept confident" restores
// them; Save PATCHes exactly the selected columns; a locked plan is read-only.
import { expect, test, type Page } from "@playwright/test";
import type { Answer, Handlers } from "./stub-api";

const PLAN_PENDING = {
  job_id: "job-plan",
  status: "PENDING_DB_CREATE",
  amendable: true,
  tables: [
    {
      table: "company",
      destination_table: "company",
      key_columns: ["id"],
      extra_columns: {},
      columns: [
        {
          column: "company_name",
          source_type: "text",
          semantic_type: null,
          decided_by: null,
          suggestion: {
            semantic_type: "COMPANY_NAME",
            confidence: 0.9,
            validated_share: 1.0,
            sampled: 200,
            reason: "field name matches a company-name pattern",
          },
          destination_type: null,
          companion_column: null,
        },
        {
          column: "taxonomy_like",
          source_type: "text",
          semantic_type: null,
          decided_by: null,
          suggestion: {
            semantic_type: "PERSON_NAME",
            confidence: 0.8,
            validated_share: 0.25,
            sampled: 4,
            reason: "field name matches a name pattern",
          },
          destination_type: null,
          companion_column: null,
        },
        {
          // C (default-tick bar): confidence clears 0.85 but only 30% of the
          // sampled values validate — under the >= 0.5 rule it must NOT be
          // pre-ticked, even though some values do validate.
          column: "phone_like",
          source_type: "text",
          semantic_type: null,
          decided_by: null,
          suggestion: {
            semantic_type: "PHONE",
            confidence: 0.87,
            validated_share: 0.3,
            sampled: 10,
            reason: "values partially match a phone number",
          },
          destination_type: null,
          companion_column: null,
        },
        {
          // A (ranked alternatives): the reviewer can pick PHONE here
          // instead of the weak top guess, without retyping anything.
          column: "order_ref",
          source_type: "text",
          semantic_type: null,
          decided_by: null,
          suggestion: {
            semantic_type: "IDENTIFIER",
            confidence: 0.7,
            validated_share: 0.9,
            sampled: 50,
            reason: "values look like identifiers",
            alternatives: [
              {
                semantic_type: "PHONE",
                confidence: 0.6,
                validated_share: 0.1,
                reason: "values partially match a phone number",
              },
              {
                semantic_type: "TAX_ID",
                confidence: 0.55,
                validated_share: 0.0,
                reason: "field name matches a vat pattern",
              },
            ],
          },
          destination_type: null,
          companion_column: null,
        },
        {
          column: "description",
          source_type: "text",
          semantic_type: null,
          decided_by: null,
          suggestion: null,
          destination_type: null,
          companion_column: null,
        },
      ],
    },
  ],
};

function handlers(patchAnswer: Answer): Handlers {
  return {
    "GET /clone-jobs/job-plan": () => ({
      body: { job_id: "job-plan", status: "PENDING_DB_CREATE", tables: ["company"] },
    }),
    "GET /clone-jobs/job-plan/plan": () => ({ body: PLAN_PENDING }),
    "PATCH /clone-jobs/job-plan/plan": (request) => {
      // Fill the caller's body object in place: `sent` must observe it.
      Object.assign(patchAnswer.body as object, JSON.parse(request.postData() ?? "{}"));
      return patchAnswer;
    },
  };
}

async function openPlan(page: Page, patchAnswer: Answer) {
  await page.route("**/normalization/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace(/^\/normalization/, "");
    const h = handlers(patchAnswer)[`${request.method()} ${path}`];
    const answer = h ? h(request) : { status: 404, body: { detail: `no stub ${path}` } };
    await route.fulfill({
      status: answer.status ?? 200,
      contentType: "application/json",
      body: JSON.stringify(answer.body),
    });
  });
  await page.goto("/#/jobs/job-plan/plan");
}

test("suggestions show with confidence, validated share and reason; unsuggested columns stay out", async ({ page }) => {
  await openPlan(page, { body: {} });
  await expect(page.getByRole("cell", { name: "COMPANY_NAME", exact: true })).toBeVisible();
  await expect(page.getByText("100% of 200")).toBeVisible();
  await expect(page.getByText("field name matches a company-name pattern")).toBeVisible();
  // `description` has no suggestion and must not appear as a row here.
  await expect(page.getByRole("checkbox", { name: /company\.description/ })).toHaveCount(0);
  // The default (owner 2026-11-26): the confident suggestion is already
  // ticked on arrival; the contradicted 0.8 one is not.
  await expect(page.getByRole("checkbox", { name: "Accept COMPANY_NAME for company.company_name" })).toBeChecked();
  await expect(
    page.getByRole("checkbox", { name: "Accept PERSON_NAME for company.taxonomy_like" }),
  ).not.toBeChecked();
  await expect(page.getByTestId("selected-count")).toHaveText("1 selected");
});

test("the default can be unticked, and Accept confident restores the confident ones", async ({ page }) => {
  await openPlan(page, { body: {} });
  await page.getByRole("checkbox", { name: "Accept COMPANY_NAME for company.company_name" }).uncheck();
  await expect(page.getByTestId("selected-count")).toHaveText("0 selected");
  await page.getByTestId("accept-confident").click();
  await expect(page.getByRole("checkbox", { name: "Accept COMPANY_NAME for company.company_name" })).toBeChecked();
  await expect(
    page.getByRole("checkbox", { name: "Accept PERSON_NAME for company.taxonomy_like" }),
  ).not.toBeChecked();
  await expect(page.getByTestId("selected-count")).toHaveText("1 selected");
});

test("Save sends PATCH with exactly the selected table/columns", async ({ page }) => {
  const sent: Record<string, unknown> = {};
  await openPlan(page, { body: sent });
  // company_name is ticked by default; taxonomy_like is ticked explicitly to
  // prove a hand-chosen weak suggestion rides along too.
  await page.getByRole("checkbox", { name: "Accept PERSON_NAME for company.taxonomy_like" }).check();
  await page.getByTestId("save-plan").click();
  await expect(page.getByTestId("plan-saved")).toBeVisible();
  await expect.poll(() => JSON.stringify(sent)).toBe(
    JSON.stringify({ field_configs: { company: { company_name: "COMPANY_NAME", taxonomy_like: "PERSON_NAME" } } }),
  );
});

test("a save the API refuses (plan locked meanwhile) shows its message", async ({ page }) => {
  await openPlan(page, { status: 409, body: { detail: "plan can only be amended while PENDING_DB_CREATE" } });
  await page.getByRole("checkbox", { name: "Accept COMPANY_NAME for company.company_name" }).check();
  await page.getByTestId("save-plan").click();
  await expect(page.getByText("plan can only be amended while PENDING_DB_CREATE")).toBeVisible();
});

test("C: confidence over the bar but under half the values validating stays unticked", async ({ page }) => {
  await openPlan(page, { body: {} });
  // phone_like: confidence 0.87 (over 0.85) with validated_share 0.30 — the
  // DEFAULT-tick bar (owner 2026-12-03) requires the values to back it.
  await expect(page.getByRole("checkbox", { name: "Accept PHONE for company.phone_like" })).not.toBeChecked();
  // Still selectable by hand.
  await page.getByRole("checkbox", { name: "Accept PHONE for company.phone_like" }).check();
  await expect(page.getByRole("checkbox", { name: "Accept PHONE for company.phone_like" })).toBeChecked();
});

test("A: a ranked alternative can be picked instead of the top guess and is what Save sends", async ({ page }) => {
  const sent: Record<string, unknown> = {};
  await openPlan(page, { body: sent });
  const alt = page.getByTestId("alt-company-order_ref");
  await expect(alt).toBeVisible();
  await alt.click();
  await page.getByRole("option", { name: "PHONE — 0.60" }).click();
  // The alternative is the selection: top-guess checkbox stays unticked.
  await expect(page.getByRole("checkbox", { name: "Accept IDENTIFIER for company.order_ref" })).not.toBeChecked();
  await expect(page.getByTestId("selected-count")).toHaveText("2 selected"); // + company_name default
  await page.getByTestId("save-plan").click();
  await expect(page.getByTestId("plan-saved")).toBeVisible();
  await expect.poll(() => JSON.stringify(sent)).toBe(
    JSON.stringify({ field_configs: { company: { company_name: "COMPANY_NAME", order_ref: "PHONE" } } }),
  );
});
