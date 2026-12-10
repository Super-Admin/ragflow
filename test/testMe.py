lst = [1, 2, 3]
lst.append(4)      # 追加 → [1, 2, 3, 4]
lst[0] = 99        # 修改 → [99, 2, 3, 4]
lst.remove(2)      # 删除 → [99, 3, 4]
print(lst)