# Marketing internships

Live page: https://melbatost.github.io/marketing-jobs/

A job board for paid marketing internships. It checks company job boards every four hours and lists marketing, brand, growth, content, creative, communications and community internships on one page.

## How it works

- `companies.json` lists the companies to check and which job board each one uses (Greenhouse, Lever, Ashby, Workable, SmartRecruiters or Teamtailor). Startups with no job board can be added as a careers page.
- It also reads six public lists and keeps the marketing roles: [SimplifyJobs/Summer2027-Internships](https://github.com/SimplifyJobs/Summer2027-Internships), [coawp-com/US-Business-Internships-2027](https://github.com/coawp-com/US-Business-Internships-2027), [notify-careers/summer-2027-marketing-internships-us](https://github.com/notify-careers/summer-2027-marketing-internships-us), [zapplyjobs/Internships-2027](https://github.com/zapplyjobs/Internships-2027), [YC's marketing jobs](https://www.ycombinator.com/jobs/role/marketing) and [InternScout](https://internscout.org/)'s public data. InternScout is read from the `data` branch of [bpmcginley/InternshipFinder](https://github.com/bpmcginley/InternshipFinder) on GitHub, never from internscout.org, since its terms bar scripted requests.
- A list role only shows up if the list gives the company's own link. Tracking bits like `utm_source` get stripped. Zapply hides most links behind its own redirect, so only its Greenhouse, Ashby and Lever roles make it in. YC links go to the posting on YC, since that's where YC startups post.
- Only US roles are kept. A role stays if any of its locations is in the US.
- `scripts/fetch_jobs.py` reads each board's public job feed, keeps internships in marketing-type roles, and writes `docs/jobs.json`.
- A GitHub Action runs the script every four hours and saves the results.
- GitHub Pages serves `docs/index.html`, which shows the roles with filters.

Each listing links straight to the company's own posting.

## Add a company

1. Open the company's careers page and click into any job.
2. Look at the link:
   - `jobs.ashbyhq.com/SLUG/...` means `"board": "ashby"`
   - `boards.greenhouse.io/SLUG/...` or `job-boards.greenhouse.io/SLUG/...` means `"board": "greenhouse"`
   - `jobs.lever.co/SLUG/...` means `"board": "lever"`
   - `apply.workable.com/SLUG/...` means `"board": "workable"`
   - `jobs.smartrecruiters.com/SLUG/...` means `"board": "smartrecruiters"`
   - A Teamtailor careers site means `"board": "teamtailor"` with the site's host as the slug, like `careers.endeavor.org`
   - No job board at all? Use `"board": "page"` with the careers page URL as the slug. Every internship on that page shows up.
3. Add a line to `companies.json`, like `{"name": "Figma", "board": "greenhouse", "slug": "figma"}`.

Add `"tags": ["startup"]` to put it under the Startups filter. Add `"tags": ["b2b"]` or `"tags": ["b2b-finance"]` if you want the page to flag it.

Not sure which board a company uses? Put it in `probe/candidates.json` and run the "Probe boards" action. It tries the common slugs on every board and writes what it finds to `probe/results.json`.

Companies can also come from a Notion database. Add repository secrets named `NOTION_TOKEN` and `NOTION_COMPANIES_DB`. The database needs a "Job board" select and a "Board slug" text property. Rows with Type set to Startup get the startup tag.

## Filters

"Startups only" shows roles from companies tagged startup, plus every YC role. By default the page hides remote-only roles, MBA and PhD roles, and B2B finance companies. Roles under $20/hr show with a flag, and there's a filter to hide them. Each filter can be switched off on the page.
