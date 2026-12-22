/* Which CommsUnit silhouette, rotor blades and color an aircraft gets, from its ICAO type code, broadcast category,
   callsign and address. Ported from CommsUnit's Host.cs (FamilyOf, HeliRefine, BladesOf, KindFromFamily, KindOf, Role)
   for Pi SkyHarbor Feeder: https://github.com/WA7JH/commsunit

   Copyright (c) 2026 Jamie Hughes, WA7JH. GNU General Public License v3; see LICENSE in this folder. */
'use strict';
const AC_FAMILIES = {
  h65:'AS65 EC55',
  h60:'H60 S70',
  h47:'H47',
  v22:'V22',
  c130:'C130 C30J L100 P3 E2 C2',
  tprop:'C27J DH8A DH8B DH8C DH8D AT43 AT45 AT72 AT75 AT76 DHC6 SW4 JS41 SF34 D328 B190 C212 CN35 C295',
  twin:'BE20 BE9L BE30 B350 BE10 BE55 BE58 BE95 PA34 PA31 PA44 PA23 PA27 C310 C340 C414 C421 DA42 DA62 AC50 AC90 MU2 P68 PAY2 PAY3',
  small:'C150 C152 C170 C172 C177 C180 C182 C185 C206 C207 C210 C208 PC6 DHC2 DHC3 AN2 CH7A CH7B BL8 KODI GA8',
  smalllo:'P28A P28B P28R P28T P32R PA32 P46T PA46 SR20 SR22 S22T BE33 BE35 BE36 M20P M20T DA40 TBM7 TBM8 TBM9 COL4 RV7 RV8 RV10 AA5 T6 TEX2',
  pc12:'PC12',
  narrow:'P8 C40 C32',
  quad:'K35R K35E E3TF E3CF C17 C5M E6',
  wide:'KC46 K46',
  drone:'Q4 Q9 MQ9 RQ4 UAV'
};
const AC_PATTERNS = [
  ['wide', /^(A3[0-5]\d|A35K|B7[6-8]\d|B77[LW]|B78X|A33[0-9]|MD11|DC10|L101)$/],
  ['narrow', /^(A31[89]|A32\d|A[12][019]N|B73\d|B3[789]M|B3XM|B7[12]\d|B75\d|E1[79]\d|E2[79]\d|E75[LS]|BCS[13]|A220)$/],
  ['quad', /^(B74\d|B74[SR]|A38\d|A34\d)$/],
  ['rj', /^(CRJ\d|CRJX|E1[34]5|E135|E145|E35L|DC9\d?|MD8\d|MD9\d|F70|F100)$/],
  ['bizjet', /^(C5\d\d|C5\dM|C[2-7]\dX|C25[ABCM]|C6[58]\d|C68A|C7[05]\d|CL[36]\d|GL[FX]\d|GLEX|GL[57]T|LJ\d\d|FA\d\w|F2TH|F900|E5[05]P|HDJT|PC24|SF50|G[12][58]0|BE40|H25[AB]|PRM1|EA50|C510)$/],
  ['heli', /^H\d\d|^(R22|R44|R66|B0[56]|B[24][0-9]{2}|EC\d\d|AS\d\d|A1[0-9]{2}|S76|S92|MD[56]\d|H500|BK17|EXPL|AW\d+)$/],
  ['fighter', /^(F1[4-8]|F18[SH]?|F22|F35|EA18|F5|T38|A10|EUFI|RFAL|TOR|F16|F15)$/]
];
const AC_BLADES = {2:'R22 R44 R66 B06 B06T B505 B204 B205 UH1 B212 B214 B222 B230 AH1 B47G H12', 3:'AS50 AS55 EC30 EC20 H269 S300 EN28 EN48 G2CA H47 V22 AS15 ALO3 ALO2', 4:'B407 B412 B427 B429 B430 EC35 EC45 BK17 AS65 AS32 S76 S92 H60 S70 A109 A119 B105 NH90 H64 A129 H500 S58 H1Z', 5:'S61 A139 A169 A189 EC55 H160 EC75 EC25 MD52 MD53 EXPL MD90 B525 MI8 MI17 EH10 A149', 6:'MD60 H53 S64', 7:'H53S', 8:'MI26'};
const AC_FENESTRON = new Set('AS65 EC20 EC30 EC35 EC45 EC55 H160'.split(' '));   // helicopters with a shrouded tail rotor
const AC_MIL_CALLS = /^(RCH|REACH|CNV|NAVY|PAT|EVAC|SPAR|SAM|VV|BOXER|KNIFE|TOPCAT|RRR|CFC|ASCOT|HKY|IAM|GAF|ROF|CGX)\d/;
const AC_FAM = {}, AC_BL = {};
for (const [f, codes] of Object.entries(AC_FAMILIES)) codes.split(' ').forEach(c => AC_FAM[c] = f);
for (const [n, codes] of Object.entries(AC_BLADES)) codes.split(' ').forEach(c => AC_BL[c] = +n);

// The general kind, from the category the aircraft sends (A7 is a rotorcraft, A1 is light, and so on).
function acKind(cat, call){
  if (cat === 'A7') return 'heli'; if (cat === 'B1') return 'glider'; if (cat === 'B2') return 'balloon';
  if (cat === 'A1' || cat === 'B4' || cat === 'B6') return 'small'; if (/^A[2-6]$/.test(cat)) return 'large';
  return /^C6[05]\d\d$/.test(call) ? 'heli' : '';
}
// desc is the type's ICAO description, such as L1P: land plane, one piston engine. CommsUnit doesn't use it; here it
// covers the types its tables leave out.
function acFamily(code, desc, call, kind){
  if (/^C65\d\d$/.test(call)) return 'h65'; if (/^C60\d\d$/.test(call)) return 'h60';   // Coast Guard
  if (AC_FAM[code]) return AC_FAM[code]; if (code === 'GLID') return 'glider'; if (code === 'BALL' || code === 'SHIP') return 'balloon';
  if (code) for (const [f, rx] of AC_PATTERNS) if (rx.test(code)) return f;
  if (/^(heli|glider|balloon)$/.test(kind)) return kind;
  if (/^H\d/.test(desc)) return 'heli'; if (/^[LSA]1[PT]$/.test(desc)) return 'small'; if (/^[LSA]2P$/.test(desc)) return 'twin'; if (/^[LSA]2T$/.test(desc)) return 'tprop';
  return '';
}
function acRole(hex, call){
  if (/^(C\d{4}|CG\d{3,4}|COASTGUARD\d*|COAST GUARD.*)$/.test(call)) return 'cg';
  if (/^(TNKR|TANKER|TKR|AIRATTACK|ATTACK|CALFIRE|CDF)\d*/.test(call)) return 'fire';
  if (/^(LIFEGUARD|LIFE|MEDEVAC|LN\d)/.test(call)) return 'med';
  const v = /^[0-9A-F]{6}$/.test(hex) ? parseInt(hex, 16) : 0;
  return v >= 0xADF7C8 && v <= 0xAFFFFF || AC_MIL_CALLS.test(call) ? 'mil' : '';
}
function acSymbol(a){
  const code = (a.t || '').toUpperCase(), call = (a.flight || '').toUpperCase(), kind = acKind(a.cat || '', call);
  let fam = acFamily(code, a.desc || '', call, kind); if (fam === 'heli' && AC_FENESTRON.has(code)) fam = 'h65';
  const bl = !/^(heli|h65|h60|h47)$/.test(fam) ? 0 : fam === 'h47' ? 3 : AC_BL[code] || (/^C6[05]\d\d$/.test(call) || fam !== 'heli' ? 4 : 0);
  return {fam, bl, role:acRole((a.hex || '').toUpperCase(), call),
    kind:/^(heli|h65|h60|h47|v22)$/.test(fam) ? 'heli' : /^(small|smalllo|pc12|twin)$/.test(fam) ? 'small' : /^(glider|balloon)$/.test(fam) ? fam : fam ? 'large' : kind};
}
