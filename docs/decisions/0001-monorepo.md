# 0001. One repository for everything

Date: 2026-12-30. Status: accepted.

**Decision:** all services, contracts, libraries and infrastructure live in one repository. The web app was meant to as well, but has its own (decision 0034). Contracts sit together in `contracts/`, not inside each service.

**Why:** a contract change and the code that uses it can be reviewed and merged together. CI can compare every contract against the main branch in one place.

**Cost:** CI must work out which services changed, or every commit builds everything.

**Rejected:** one repository per service. A solo developer would spend the time on versioning shared contracts.
