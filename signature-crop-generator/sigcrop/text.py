"""Made-up printed text for the signing block: names, companies, titles, headings. All synthetic: no real person or
company is meant."""

from __future__ import annotations

import random

FIRST = [
    "Andi", "Budi", "Citra", "Dewi", "Eka", "Fajar", "Gita", "Hendra", "Indah", "Joko", "Kartika", "Lestari", "Maya",
    "Nanda", "Oki", "Putri", "Rizky", "Sari", "Teguh", "Utami", "Wahyu", "Yuni", "Zahra", "Agus", "Bayu", "Dimas",
    "Fitri", "Hadi", "Intan", "Lukas", "Mega", "Nur", "Rahmat", "Siti", "Tono", "Wulan", "Yoga", "Arif", "Bella",
]  # fmt: skip
LAST = [
    "Santoso", "Wijaya", "Pratama", "Saputra", "Lestari", "Kurniawan", "Hidayat", "Siregar", "Nasution", "Simanjuntak",
    "Wibowo", "Halim", "Gunawan", "Susanto", "Purnama", "Setiawan", "Hakim", "Rahman", "Utomo", "Permana", "Sitorus",
    "Harahap", "Daulay", "Pangaribuan", "Syahputra", "Nugroho", "Prasetyo", "Ramadhan", "Anggraini", "Puspita",
]  # fmt: skip
CO_A = ["Mitra", "Karya", "Sinar", "Prima", "Global", "Nusa", "Cipta", "Bina", "Graha", "Daya", "Tunas", "Duta", "Panca"]
CO_B = ["Teknindo", "Persada", "Sejahtera", "Mandiri", "Utama", "Abadi", "Sentosa", "Makmur", "Solusi", "Gemilang"]
CO_C = ["", "", "Indonesia", "Services", "Group", "Internasional"]
CITIES = ["Jakarta", "Bandung", "Surabaya", "Semarang", "Medan", "Makassar", "Bekasi", "Tangerang", "Depok", "Bogor"]
MONTHS = ["Januari", "Februari", "Maret", "April", "Mei", "Juni", "Juli", "Agustus", "September", "Oktober", "November",
          "Desember"]  # fmt: skip
VENDOR_TITLES = ["HR Manager", "Direktur", "Direktur Operasional", "Manajer Personalia", "HRD dan Hukum",
                 "Senior Manager HRD", "HR & GA Manager", "Kepala Divisi Human Capital", "General Manager"]  # fmt: skip
EMPLOYEE_TITLES = ["Tenaga Kerja", "Karyawan", "Pekerja", "Admin Gudang", "Staff Administrasi", "Kurir",
                   "Customer Service", "Operator Produksi", "Sales Promotor", "Driver"]  # fmt: skip
CLOSING = [
    "Demikian perjanjian ini dibuat dan ditandatangani oleh PARA PIHAK dalam keadaan sadar tanpa paksaan dari pihak",
    "manapun, dibuat dalam rangkap 2 (dua) bermeterai cukup yang masing-masing mempunyai kekuatan hukum yang sama.",
    "Hal-hal yang belum diatur dalam perjanjian ini akan diatur kemudian dalam addendum yang disepakati bersama.",
    "PARA PIHAK menyatakan telah membaca, memahami, dan menyetujui seluruh isi perjanjian ini.",
]  # fmt: skip


def person(rng: random.Random) -> str:
    words = [rng.choice(FIRST)] + ([rng.choice(LAST)] if rng.random() < 0.9 else []) + (
        [rng.choice(LAST)] if rng.random() < 0.25 else [])  # fmt: skip
    name = " ".join(words)
    if rng.random() < 0.1:
        name += rng.choice([", S.E.", ", S.Kom", ", S.H.", ", M.M."])
    return name.upper() if rng.random() < 0.25 else name


def company(rng: random.Random) -> tuple[str, str, str]:
    """(name, acronym, city)."""
    words = [rng.choice(CO_A), rng.choice(CO_B)] + ([c] if (c := rng.choice(CO_C)) else [])
    form = rng.choice(["PT", "PT.", "PT", "CV"])
    return f"{form} {' '.join(words)}", "".join(w[0] for w in words).upper(), rng.choice(CITIES)


def date_line(rng: random.Random) -> str:
    return f"{rng.choice(CITIES)}, {rng.randint(1, 28)} {rng.choice(MONTHS)} {rng.randint(2024, 2049)}"


def headings(rng: random.Random, side: str, company_name: str) -> list[str]:
    """The lines over a party's signing space."""
    if side == "vendor":
        label = rng.choice(["PIHAK PERTAMA", "PENGUSAHA", "PERUSAHAAN"])
        return rng.choice([
            [f"{label},", company_name], ["Ditandatangani untuk dan atas nama", company_name],
            ["Untuk dan atas nama", company_name], [company_name], [f"{label},"],
        ])  # fmt: skip
    label = rng.choice(["PIHAK KEDUA", "TENAGA KERJA", "KARYAWAN", "PEKERJA"])
    return rng.choice([[f"{label},"], ["Diterima dan dimengerti oleh", "Tenaga Kerja"], ["Yang menerima,"],
                       ["Tenaga Kerja,"], ["Karyawan,"]])  # fmt: skip


def title(rng: random.Random, side: str) -> str:
    return rng.choice(VENDOR_TITLES if side == "vendor" else EMPLOYEE_TITLES)


def signature_text(rng: random.Random, name: str) -> str:
    """What a signer writes: part of their name."""
    words = [w.capitalize() for w in name.split(",")[0].replace(".", " ").split() if w]
    if len(words) == 1:
        return words[0]
    return rng.choice([" ".join(words[:2]), words[0], f"{words[0][0]}. {words[-1]}", f"{words[0]} {words[-1][0]}.",
                       words[-1]])  # fmt: skip
