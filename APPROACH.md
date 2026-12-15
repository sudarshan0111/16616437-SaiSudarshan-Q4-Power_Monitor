# CNC Energy Monitoring and Cost Optimization System

## Project Approach

1. **Database Design:** Used SQLite (`cnc_monitor.db`) to store users, 12 CNC machines, meter assignments, raw packets, manual adjustments and alerts.

2. **Backend Development:** Used Python and FastAPI to develop REST APIs for receiving machine telemetry and managing alerts and corrections.

3. **Data Ingestion:** Accepted JSON readings containing packet ID, meter ID, timestamp, kW and cumulative kWh. Implemented duplicate detection, timestamp normalization and fault handling.

4. **Energy Calculation:** Calculated energy consumption using cumulative meter readings and handled meter resets.

5. **Machine Monitoring:** Identified machine status as Cutting, Idle or Off using predefined power thresholds.

6. **Alert Detection:** Detected sustained power overloads and idle energy wastage.

7. **Cost Analysis:** Calculated shift-wise and cell-wise energy consumption and electricity costs using IST shifts and time-of-day tariffs.

8. **Dashboard:** Built a web interface to display live machine status, active alerts, RCA notes and energy reports.

## Technologies Used

- **Python:** Backend logic and energy calculations.
- **FastAPI:** REST API development.
- **SQLite:** Database management.
- **SQL:** Data storage and retrieval.
- **HTML & CSS:** Dashboard structure and styling.
- **JavaScript:** API integration and dynamic updates.
- **Uvicorn:** Running the FastAPI server.

## Application Flow

CNC Meters → FastAPI → Data Validation → Energy Calculation → SQLite → Alerts & Reports → Web Dashboard

## Run the Application

```bash
uvicorn main:app --reload --port 8080
```

Application: http://localhost:8080

API Documentation: http://localhost:8080/docs