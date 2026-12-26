// Entry point for the vendored formatter, built like codemirror.js and loaded
// by editor.js the first time Format is used. Only the PostgreSQL dialect.
export { formatDialect, postgresql } from "sql-formatter";
