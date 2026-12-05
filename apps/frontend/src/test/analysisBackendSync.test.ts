/**
 * Guards against drift between the frontend's mirrored form rules
 * (src/lib/analysis.ts) and the backend query builder they were copied from.
 * Reads the backend source as text; it runs wherever the monorepo is checked
 * out (local and CI).
 */
import { describe, it, expect } from "vitest";
import queryBuilderSource from "../../../backend/app/services/analysis/query_builder.py?raw";
import { FUNCTION_TYPES, OPERATORS_BY_TYPE } from "@/lib/analysis";

/** Source text of a module-level assignment, from `name:` to `terminator`. */
function block(name: string, terminator = "\n}"): string {
  const start = queryBuilderSource.indexOf(`\n${name}:`);
  expect(start, `${name} not found in query_builder.py`).toBeGreaterThanOrEqual(0);
  const end = queryBuilderSource.indexOf(terminator, start);
  expect(end, `end of ${name} not found`).toBeGreaterThan(start);
  return queryBuilderSource.slice(start, end);
}

function frozensetEntries(source: string): Map<string, string> {
  const entries = new Map<string, string>();
  for (const match of source.matchAll(/"(\w+)":\s*(frozenset\(\{[^}]*\}\)|\w+)/g)) {
    entries.set(match[1], match[2]);
  }
  return entries;
}

function members(expression: string): string[] {
  return [...expression.matchAll(/"(\w+)"/g)].map((m) => m[1]).sort();
}

describe("mirrored backend rules", () => {
  it("OPERATORS_BY_TYPE matches _OPERATORS_BY_TYPE", () => {
    const backend = frozensetEntries(block("_OPERATORS_BY_TYPE"));
    expect([...backend.keys()].sort()).toEqual(Object.keys(OPERATORS_BY_TYPE).sort());
    for (const [type, expression] of backend) {
      expect([...OPERATORS_BY_TYPE[type as keyof typeof OPERATORS_BY_TYPE]].sort(), type).toEqual(
        members(expression),
      );
    }
  });

  it("FUNCTION_TYPES matches _FUNCTION_TYPES", () => {
    const allTypes = members(block("_ALL_LOGICAL_TYPES", "\n)"));
    const backend = frozensetEntries(block("_FUNCTION_TYPES"));
    expect([...backend.keys()].sort()).toEqual(Object.keys(FUNCTION_TYPES).sort());
    for (const [fn, expression] of backend) {
      const expected = expression === "_ALL_LOGICAL_TYPES" ? allTypes : members(expression);
      expect([...FUNCTION_TYPES[fn as keyof typeof FUNCTION_TYPES]].sort(), fn).toEqual(expected);
    }
  });
});
