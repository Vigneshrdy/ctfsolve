"""Self-authored stack VM. Usage: python3 vm.py <input>. Program is base64 JSON of [op, arg] pairs."""
import base64
import json
import sys

PROG = json.loads(base64.b64decode("W1siTEVOIiwyNF0sWyJJTiIsMF0sWyJYT1IiLDE3OF0sWyJBREQiLDNdLFsiQ0hLIiwyNDRdLFsiSU4iLDFdLFsiWE9SIiw1MF0sWyJBREQiLDNdLFsiQ0hLIiwxMDVdLFsiSU4iLDJdLFsiWE9SIiwxNTVdLFsiQUREIiwzXSxbIkNISyIsMjI0XSxbIklOIiwzXSxbIlhPUiIsNDddLFsiQUREIiwzXSxbIkNISyIsODddLFsiSU4iLDRdLFsiWE9SIiw5MF0sWyJBREQiLDNdLFsiQ0hLIiw0NF0sWyJJTiIsNV0sWyJYT1IiLDIyXSxbIkFERCIsM10sWyJDSEsiLDExNF0sWyJJTiIsNl0sWyJYT1IiLDU5XSxbIkFERCIsM10sWyJDSEsiLDg4XSxbIklOIiw3XSxbIlhPUiIsMjQ0XSxbIkFERCIsM10sWyJDSEsiLDE3NF0sWyJJTiIsOF0sWyJYT1IiLDE4MF0sWyJBREQiLDNdLFsiQ0hLIiwyMDFdLFsiSU4iLDldLFsiWE9SIiwxMV0sWyJBREQiLDNdLFsiQ0hLIiwxMTNdLFsiSU4iLDEwXSxbIlhPUiIsMTc3XSxbIkFERCIsM10sWyJDSEsiLDIwMl0sWyJJTiIsMTFdLFsiWE9SIiwyMjVdLFsiQUREIiwzXSxbIkNISyIsMTkzXSxbIklOIiwxMl0sWyJYT1IiLDEwM10sWyJBREQiLDNdLFsiQ0hLIiwyMF0sWyJJTiIsMTNdLFsiWE9SIiwyMzVdLFsiQUREIiwzXSxbIkNISyIsMTM3XSxbIklOIiwxNF0sWyJYT1IiLDI3XSxbIkFERCIsM10sWyJDSEsiLDcxXSxbIklOIiwxNV0sWyJYT1IiLDE4Ml0sWyJBREQiLDNdLFsiQ0hLIiwyMTRdLFsiSU4iLDE2XSxbIlhPUiIsMTcyXSxbIkFERCIsM10sWyJDSEsiLDE1N10sWyJJTiIsMTddLFsiWE9SIiw5Ml0sWyJBREQiLDNdLFsiQ0hLIiwxMDNdLFsiSU4iLDE4XSxbIlhPUiIsMTQzXSxbIkFERCIsM10sWyJDSEsiLDIzOV0sWyJJTiIsMTldLFsiWE9SIiwxOTFdLFsiQUREIiwzXSxbIkNISyIsMTQ1XSxbIklOIiwyMF0sWyJYT1IiLDExXSxbIkFERCIsM10sWyJDSEsiLDExNF0sWyJJTiIsMjFdLFsiWE9SIiw2OF0sWyJBREQiLDNdLFsiQ0hLIiw0MV0sWyJJTiIsMjJdLFsiWE9SIiw3MV0sWyJBREQiLDNdLFsiQ0hLIiwxMTVdLFsiSU4iLDIzXSxbIlhPUiIsMTYyXSxbIkFERCIsM10sWyJDSEsiLDIyNl1d"))


def run(data):
    stack, pc = [], 0
    while pc < len(PROG):
        op, arg = PROG[pc]
        pc += 1
        if op == "IN":
            stack.append(data[arg] if arg < len(data) else 0)
        elif op == "XOR":
            stack.append(stack.pop() ^ arg)
        elif op == "ADD":
            stack.append((stack.pop() + arg) & 0xFF)
        elif op == "CHK":
            if stack.pop() != arg:
                return False
        elif op == "LEN":
            if len(data) != arg:
                return False
    return True


if __name__ == "__main__":
    print("correct" if run(sys.argv[1].encode() if len(sys.argv) > 1 else b"") else "wrong")
