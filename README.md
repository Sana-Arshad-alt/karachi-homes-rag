Karachi Homes Realty: Agentic AI + RAG SaaS

Live app: https://karachihomes.duckdns.org
Author: Sana Arshad (individual final project)

An AI assistant for real estate agencies in Karachi. Customers write in English or Roman Urdu. The assistant answers from the agency's documents (RAG), searches real listings, calculates installments, saves leads, books site visits, offers rule-based discounts and recommends properties from saved preferences. When a human is needed, the chat is handed over to the agency.

1. Problem

Who: property buyers in Karachi, and the agencies that serve them.

Pain:

Simple questions (commission, payment plans, office timings) wait for a human reply, often for hours.
Buyers scroll through thousands of ads to find one flat or house in one area with their budget and bedrooms.
Agencies lose leads: details are taken by phone, visits are booked by hand, and nobody tracks which customer is serious.
2. Solution

One AI assistant per agency. There are four agencies, one per area: DHA, Bahria Town, Gulshan-e-Iqbal and Malir. A customer signs up for one agency and sees only that agency's area. An agency account sees only its own customers.

Part	What it does
RAG	Fees, plans, policies and society information are answered from our documents, retrieved with embeddings (ChromaDB). The answer is written only from the retrieved text.
Agency documents	Each agency uploads its own documents (.md or .txt) from its Documents page. The assistant searches the agency's own uploads first, then the default documents. Other agencies never see them.
Real listings	1,829 Karachi listings, filtered by area, type, bedrooms and price, shown as property cards.
Agent with tools	A tool-calling agent decides which tool to use, step by step, until it can answer (see the tool list below).
Recommendations	The customer's saved preferences (budget, bedrooms, type, size) are scored against the listings. Each recommendation shows a match percent and the reason.
Human hand-over	For a final price, legal or tax advice, or a bigger discount than allowed, the AI stops, and the agency replies in the same chat.
SaaS	Sign up and login, separate data per customer and per agency, a web UI, and a live deployment.
Mobile app	The site is a Progressive Web App (PWA): it can be installed on a phone from the browser.
3. Architecture
HTTPS
HTTPS
tool calls
Customerbrowser or installed PWA
Caddy / reverse proxyAWS EC2
Agency staffbrowser
FastAPI serverapi.py
Auth and rolessignup, login, sessions, ratelimits
Agent loopagent.py, max 5 steps
SQLiteusers, chats, leads,visits, offers, preferences
Groq LLMgpt-oss-120b / 20b
Toolstools.py
ChromaDBknowledge documents
ChromaDB1,829 listings
Gmail SMTPvisit confirmation
Kaggle Zameen CSVclean_data.py
ingest.pyembeddings
Knowledge documentsdata/knowledge/*.md

How one message is handled

The browser sends the message to /chat. The server reads the logged-in account from the session cookie and finds its agency and area. These values are never taken from the browser or the LLM.
The agent sends the conversation and the tool list to the LLM. The LLM picks a tool (or answers directly).
The server runs the tool. Every tool call is limited to the agency's area and the customer's own data. The result goes back to the LLM.
This repeats for up to 5 steps. The final answer and any property cards are returned to the browser.
If the chat is handed over, the AI stops answering. The customer's messages go to the agency screen, and the agency's reply appears in the customer's chat.
4. Agent tools
Tool	What it does
search_properties	Filtered search of real listings (type, bedrooms, price, society), limited to the agency's area. Shown as cards.
search_knowledge	RAG search over the agency documents.
calculate_installment	Down payment and monthly installment, calculated in Python.
calculate_emi	Bank loan EMI with interest (reducing balance), calculated in Python.
save_lead	Saves name and contact and scores the lead Hot, Warm or Cold.
check_available_slots / book_site_visit	Site visits with 24 hours notice, fixed slots and no double booking.
send_confirmation	E-mails the visit confirmation (Gmail SMTP, fixed template, one e-mail per booking).
negotiate_discount	Fixed rules decide the discount: cash 3%, booked visit +1%, Hot lead +1%, maximum 5%. The LLM only communicates it and cannot invent one.
search_knowledge (agency uploads)	Searches the agency's own uploaded documents first, then the default documents.
save_preferences	Remembers the customer's budget, bedrooms, type and size.
recommend_properties	Scores listings (budget 40, bedrooms 25, type 20, size 15) and returns the top matches with reasons.
escalate_to_agent	Opens a hand-over request for the human agency.

The maths (prices, installments, EMI, discounts, scores) is always done in Python, never by the LLM.

5. Roles and data isolation
	Customer	Agency
Sign up	Yes, chooses one of the 4 agencies	No. The 4 agency accounts are created by the platform.
Sees	Own chats, visits, offers, preferences and hand-over requests ("My activity"), and only listings of the chosen agency's area	Own customers, their full chats, leads, visits, offers, the hand-over requests and its own uploaded documents
Human hand-over	Waits for the reply in the same chat	Opens the customer, reads the chat, replies, marks resolved

Agency-only pages return 403 to customers. Every query is scoped on the server by the account id.

6. Data (please read)
Data	Source
Property listings	Real. Zameen.com listings from the Kaggle dataset "Zameen.com Property Data Pakistan 2023" (Karachi rows, cleaned). Prices are a 2023 snapshot.
FAQ, societies, payment plans, company policy	AI-generated demo documents. Fees, plans and policies are fictional.
Test questions	Written by the author.

Property type (house, flat or plot) is inferred from the listing name and bedrooms, because the dataset has no type column.

7. Tech stack
Backend: Python 3.12, FastAPI, Uvicorn
LLM: Groq API (openai/gpt-oss-120b for answers and the agent, openai/gpt-oss-20b for understanding the question)
RAG: ChromaDB with the default MiniLM embeddings, metadata filters
Database: SQLite (users, sessions, chats, leads, visits, offers, preferences)
Frontend: HTML, CSS and JavaScript, browser voice input (Web Speech API), PWA
Deployment: AWS EC2 (Ubuntu), systemd service, HTTPS with a free DuckDNS domain
8. Run it locally
py -3.12 -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
Copy .env.example to .env and fill it in (never commit .env):
GROQ_API_KEY=your_groq_key
AGENCY_PASSWORD=a_strong_password_for_the_4_agency_accounts
GMAIL_ADDRESS=optional
GMAIL_APP_PASSWORD=optional
The cleaned listings are in data/clean/properties.csv. To rebuild them, put the Kaggle CSV at data/raw/archive/zameen.csv and run python clean_data.py.
Build the vector database: python ingest.py
Start the app: python api.py, then open http://127.0.0.1:8000

Agency login: choose the agency on the first page, then enter AGENCY_PASSWORD.

9. Mobile app (PWA)

The site is installable. On Android (Chrome or Edge) press Install app in the page, or the browser menu, Add to Home screen. On iPhone (Safari) use Share, Add to Home Screen. The app opens full screen with its own icon. It needs HTTPS (the live link has it) and an internet connection to chat.

10. Deployment (AWS EC2)
Launch an Ubuntu 24.04 EC2 instance, with ports 22 (your IP only), 80 and 443 open.
Clone the repo, create a virtual environment, install the requirements, create .env, run python ingest.py.
Run the app with a systemd service (uvicorn api:app --host 127.0.0.1 --port 8000).
Put a reverse proxy (Caddy) in front for automatic HTTPS, pointing a DuckDNS domain at the instance.
Update with git pull and sudo systemctl restart karachi.
11. Security notes (demo level)
Passwords are stored as salted PBKDF2 hashes. Session tokens are stored hashed. The cookie is HttpOnly (and Secure on HTTPS). Login and chat are rate limited.
The agency, customer and area limits come from the server session, never from the LLM or the browser.
There is no e-mail verification and no password reset, so this is not production ready.
12. Limitations
Listings are a 2023 snapshot, not live data.
Agency uploads accept only .md and .txt (up to 100 KB, 10 documents). PDF upload is a next step. The default documents are still shared by all agencies and are used when an agency has uploaded nothing.
One email belongs to one agency. A customer who wants another agency uses another email.
Visit-confirmation e-mails need a host that allows outgoing SMTP. Some free hosts block it.
The test questions were written by the same author as the documents, so scores are optimistic. eval_rag.py was last run before the agent was added, so re-run it for fresh numbers.
Very short Roman Urdu messages can get an English answer.
Voice input uses the browser's speech service (Chrome or Edge).
The Groq free tier has usage limits. Agent mode uses about 3,000 tokens per question.
The mobile app is a PWA, not a native Android or iOS app.
13. Credits

UI inspired by "State: Real Estate Agency" by Surja Sen Das Raj and the "Radiant" real estate concept (Dribbble), and by a DreamHomes real estate layout. The house and skyline images are drawn in SVG.