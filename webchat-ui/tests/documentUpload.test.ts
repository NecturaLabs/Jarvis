import { expect, test } from "bun:test";
import { documentUpload } from "../src/lib/documentUpload";

test("Upload a new document without a text conversion or overwrite flag", async () => {
  const bytes = new Uint8Array(256 * 1024).fill(255);
  const result = await documentUpload(new File([bytes], "Visit.DOCX"), "Intake");
  expect(result).toEqual({version: 2, encoding:"base64",path:"Intake/Visit.DOCX",content:Buffer.from(bytes).toString("base64")});
});
test("Reject unsupported, empty, oversized and unsafe names",async()=>{
  for(const name of ["bad.exe","../visit.pdf","bad\\test.xlsx",".private.docx"]) {
    await expect(documentUpload(new File(["x"],name),"")).rejects.toThrow();
  }
  await expect(documentUpload(new File([],"Blank.pdf"),"")).rejects.toThrow();
  await expect(documentUpload(new File([new Uint8Array(16*1024*1024+1)],"Large.pdf"),"")).rejects.toThrow();
});
