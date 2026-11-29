import json
import urllib.request
import urllib.error

BASE = "http://localhost:8000"


def post_json(path, body, token=None):
    data = json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8") or "{}")


def main():
    # 1. Log in as receptionist
    status, body = post_json("/api/auth/login", {
        "username": "receptionist",
        "password": "reception123",
    })
    print(f"LOGIN: {status}")
    if status != 200:
        print(body)
        return
    token = body["accessToken"]
    print(f"  role: {body.get('role')}, name: {body['user'].get('fullName')}\n")

    # 2. New walk-in patient (phone not in database yet)
    new_patient = {
        "fullName": "Test Walkin",
        "phone": "5550007788",
        "dob": "1995-05-10",
        "gender": "Male",
        "email": "testwalkin@example.com",
        "bloodGroup": "O+",
        "allergies": [],
        "chiefComplaint": "Fever",
        "assignedDoctor": "Dr. Sarah Jenkins",
        "department": "Internal Medicine & Cardiology",
        "room": "Room 302",
        "consultationFee": 50,
        "isEmergency": False,
        "priority": "Routine",
    }
    status, body = post_json("/api/auth/intake", new_patient, token)
    print(f"INTAKE NEW PATIENT: {status}")
    print(json.dumps(body, indent=2), "\n")

    # 3. Returning patient (Liam, phone 5559021101, already in database)
    returning_patient = {
        "fullName": "Liam Anderson",
        "phone": "5559021101",
        "dob": "1976-04-12",
        "gender": "Male",
        "bloodGroup": "O+",
        "allergies": ["Penicillin"],
        "assignedDoctor": "Dr. Sarah Jenkins",
        "department": "Internal Medicine & Cardiology",
        "room": "Room 302",
        "consultationFee": 50,
        "isEmergency": False,
        "priority": "Routine",
    }
    status, body = post_json("/api/auth/intake", returning_patient, token)
    print(f"INTAKE RETURNING PATIENT (Liam): {status}")
    print(json.dumps(body, indent=2), "\n")


if __name__ == "__main__":
    main()